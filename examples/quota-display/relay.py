#!/usr/bin/env python3
"""Read-only LAN relay that turns a corral quota snapshot into display rows.

The relay polls the aggregator's ``GET /v1/quota/snapshot`` with the read
token and serves a compact ``GET /display.json`` for a small screen on the
local network. The screen never holds the aggregator's read token. Everything
the screen shows (labels, colours, countdowns, pace text) is computed here, so
most layout changes need no firmware flash.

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
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.request import Request, build_opener, ProxyHandler

SCHEMA_VERSION = 2
MAX_UPSTREAM_BYTES = 1024 * 1024
UPSTREAM_TIMEOUT_S = 5.0
CACHE_S = 20.0
# A screen that drops off Wi-Fi mid-request leaves a half-open connection. Without a
# timeout each one holds a file descriptor for good, until the relay runs out.
CLIENT_TIMEOUT_S = 10.0
WATCHDOG_EVERY_S = 60.0
WATCHDOG_FAILURES = 5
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
    color = "grey" if amount is None else "red" if amount <= 0 else "amber" if amount < LOW_BALANCE else "green"
    empty = amount is not None and amount <= 0
    return {"kind": "b", "name": label, "big": _money(balance), "color": color,
            "pace": "empty" if empty else "", "pc": "red" if empty else "grey"}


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
    row = {"kind": "w", "name": label, "win": "", "big": "?", "pct": -1, "color": "grey",
           "reset": "", "pace": "no reading", "pc": "grey", "p5": -1}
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
    exhausts = _ts(binding.get("exhausts_at"))
    projected_left = _num(binding.get("projected_left_at_reset_pct"))
    if blocked and blocked > now:
        row["color"], row["pace"] = "red", f"blocked {duration((blocked - now).total_seconds())}"
    elif used is not None and used >= 100:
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
        if (isinstance(constraint, dict) and constraint is not binding
                and window_label(str(constraint.get("id", ""))) == "5h" and _ts(constraint.get("resets_at"))):
            five = _num(constraint.get("pct_used"))
            if five is not None:
                row["p5"] = round(max(0.0, min(100.0, five)))
            break
    return row


def build_rows(snapshot: dict, now: datetime, order: list[str], labels: dict[str, str]) -> list[dict]:
    pools = [p for p in snapshot.get("pools") or [] if isinstance(p, dict) and isinstance(p.get("pool"), str)]
    rank = {name: index for index, name in enumerate(order)}
    pools.sort(key=lambda p: (rank.get(p["pool"], len(rank)), p["pool"]))
    rows = []
    for pool in pools:
        name = pool["pool"]
        if order and name not in rank and "*" not in rank:
            continue
        label = labels.get(name) or default_label(name)
        row = _row_balance(pool, label) if pool.get("kind") == "metered" else _row_window(pool, label, now)
        confidence = pool.get("effective_confidence") or pool.get("confidence")
        flag = ""
        if pool.get("diagnostic"):
            flag = str(pool["diagnostic"])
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
        cg.CGGetOnlineDisplayList.argtypes = [ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32),
                                              ctypes.POINTER(ctypes.c_uint32)]
        cg.CGDisplayIsAsleep.argtypes = [ctypes.c_uint32]
        cg.CGDisplayIsAsleep.restype = ctypes.c_bool
        ids, count = (ctypes.c_uint32 * 16)(), ctypes.c_uint32()
        if cg.CGGetOnlineDisplayList(16, ids, ctypes.byref(count)) != 0:
            return None
        return any(not cg.CGDisplayIsAsleep(ids[i]) for i in range(count.value))
    except (OSError, AttributeError):
        return None


class Relay:
    def __init__(self, env: dict[str, str]):
        self.url = env["CORRAL_QUOTA_SNAPSHOT_URL"]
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

    def snapshot(self) -> dict:
        with self._lock:
            if self._cached and time.monotonic() - self._cached[0] < CACHE_S:
                return self._cached[1]
            headers = {"Authorization": f"Bearer {self.read_token}"} if self.read_token else {}
            with self._opener.open(Request(self.url, headers=headers), timeout=UPSTREAM_TIMEOUT_S) as response:
                body = response.read(MAX_UPSTREAM_BYTES + 1)
            if len(body) > MAX_UPSTREAM_BYTES:
                raise ValueError("snapshot too large")
            payload = json.loads(body)
            if not isinstance(payload, dict) or payload.get("schema_version") != 1:
                raise ValueError("unexpected snapshot schema")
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
            snapshot = self.snapshot()
        except Exception as exc:  # noqa: BLE001 - the screen shows a short reason, never the URL or token
            payload.update(ok=False, error=type(exc).__name__[:32])
            return payload
        as_of = _ts(snapshot.get("as_of"))
        if as_of:
            payload["updated"] = as_of.astimezone().strftime("%H:%M")
        payload["rows"] = build_rows(snapshot, now, self.order, self.labels)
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
        timeout = CLIENT_TIMEOUT_S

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


def self_check(bind: str, port: int, token: str) -> None:
    """Fetch the relay's own rows the way the screen does; raise unless they are good."""
    host = "127.0.0.1" if bind in ("", "0.0.0.0") else bind
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    request = Request(f"http://{host}:{port}/display.json", headers=headers)
    with build_opener(ProxyHandler({})).open(request, timeout=CLIENT_TIMEOUT_S) as response:
        payload = json.loads(response.read())
    if not payload["ok"]:
        raise RuntimeError(payload["error"])


def watchdog(check, sleep=time.sleep, leave=os._exit) -> None:
    """Exit after repeated failed checks, so the service manager starts a clean process."""
    failures = 0
    while True:
        sleep(WATCHDOG_EVERY_S)
        try:
            check()
            failures = 0
        except Exception as exc:  # noqa: BLE001 - any cause counts; never log the URL or token
            failures += 1
            reason = str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
            print(f"{datetime.now(timezone.utc):%FT%TZ} self-check failed ({failures}): {reason}",
                  file=sys.stderr, flush=True)
            if failures >= WATCHDOG_FAILURES:
                leave(1)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    env = dict(os.environ)
    if "CORRAL_QUOTA_SNAPSHOT_URL" not in env:
        print("CORRAL_QUOTA_SNAPSHOT_URL is required", file=sys.stderr)
        return 2
    relay = Relay(env)
    if argv[:1] == ["--print"]:
        print(json.dumps(relay.display(), ensure_ascii=False, indent=1))
        return 0
    bind = env.get("QUOTA_DISPLAY_BIND", "127.0.0.1")
    port = int(env.get("QUOTA_DISPLAY_PORT", "8788"))
    server = ThreadingHTTPServer((bind, port), make_handler(relay))
    print(f"quota display relay listening on {bind}:{port}", file=sys.stderr, flush=True)
    check = partial(self_check, bind, port, relay.display_token)
    threading.Thread(target=watchdog, args=(check,), daemon=True).start()
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
