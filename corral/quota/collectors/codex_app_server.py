"""Codex app-server rate limits and a bounded local rollout fallback."""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

from corral.quota.collectors.base import CollectorError, WindowProvider, window
from corral.quota.collectors.transport import (
    MAX_RESPONSE_BYTES, binary_ready, environment, epoch, provider_reset, read_chunk,
)
from corral.quota.schema import (
    MAX_RESET_EXPIRIES, WINDOW_MINUTES, Diagnostic, QuotaError, iso, load_json, number, timestamp,
)

_FALLBACK_TAIL_BYTES = 4 * 1024 * 1024
_LABELS = {minutes: label for label, minutes in WINDOW_MINUTES.items()}


def _buckets(raw):
    if not isinstance(raw, dict):
        raise QuotaError("invalid Codex rate limits")
    by_id = raw.get("rateLimitsByLimitId", raw.get("rate_limits_by_limit_id"))
    if by_id is not None and not isinstance(by_id, dict):
        raise QuotaError("invalid Codex buckets")
    buckets = dict(by_id or {})
    default = raw.get("rateLimits", raw.get("rate_limits", raw))
    if isinstance(default, dict) and "codex" not in buckets:
        bucket = default.get("limitId", default.get("limit_id")) or "codex"
        if isinstance(bucket, str):
            buckets.setdefault(bucket, default)

    readings = []
    for name, bucket in buckets.items():
        if not isinstance(bucket, dict):
            raise QuotaError("invalid Codex bucket")
        for slot in ("primary", "secondary"):
            row = bucket.get(slot, bucket.get(f"{slot}_window"))
            if row is None:
                continue
            if not isinstance(row, dict):
                raise QuotaError("invalid Codex window")
            raw_minutes = row.get("windowDurationMins", row.get("window_minutes"))
            minutes = None
            if raw_minutes is not None:
                parsed = number(raw_minutes)
                if not parsed.is_integer() or not 0 < parsed <= 2**31 - 1:
                    raise QuotaError("invalid Codex quota window length")
                minutes = int(parsed)
            label = _LABELS.get(minutes, f"{minutes}m" if minutes else slot)
            reset = row.get("resetsAt", row.get("resets_at"))
            pct = number(row.get("usedPercent", row.get("used_percent")))
            readings.append(window(
                (f"{name}/{slot}", f"{name}/{label}"), label, pct, provider_reset(reset),
                minutes, row.get("providerExhausted", row.get("provider_exhausted")),
            ))
    return readings


def _reset_credits(raw: dict, now) -> dict | None:
    data = raw.get("rateLimitResetCredits")
    if not isinstance(data, dict) or not isinstance(data.get("credits"), list):
        return None
    expiries = []
    for credit in data["credits"]:
        if not isinstance(credit, dict) or credit.get("status") != "available" \
                or credit.get("resetType") != "codexRateLimits":
            continue
        try:
            expires = timestamp(epoch(credit.get("expiresAt")))
        except QuotaError:
            # The optional credit metadata must not discard otherwise good window readings.
            return None
        if expires > now:
            expiries.append(expires)
    # Count the eligible rows, not the aggregate, which cannot distinguish type or elapsed expiry.
    return {"available": len(expiries),
            "expires_at": [iso(at) for at in sorted(expiries)[:MAX_RESET_EXPIRIES]]}


class _RPC:
    def __init__(self, proc, timeout: float):
        self.proc = proc
        self.deadline = time.monotonic() + timeout
        self.buffer = bytearray()
        self.received = 0

    def send(self, message: dict) -> None:
        self.proc.stdin.write(json.dumps(message).encode() + b"\n")
        self.proc.stdin.flush()

    def result(self, ident: int):
        while True:
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                raise CollectorError(Diagnostic.TIMEOUT)
            if b"\n" in self.buffer:
                line, _, self.buffer = self.buffer.partition(b"\n")
                message = load_json(line, limit=MAX_RESPONSE_BYTES)
                if not isinstance(message, dict):
                    raise QuotaError("invalid Codex RPC response")
                if message.get("id") != ident:
                    continue
                if "error" in message:
                    raise CollectorError(Diagnostic.UNAVAILABLE)
                if "result" not in message:
                    raise QuotaError("missing Codex RPC result")
                return message["result"]
            chunk = read_chunk(self.proc.stdout, self.deadline)
            if not chunk:
                raise CollectorError(Diagnostic.UNAVAILABLE)
            self.received += len(chunk)
            if self.received > MAX_RESPONSE_BYTES:
                raise QuotaError("Codex RPC output exceeds the size limit")
            self.buffer.extend(chunk)


def _read_live(binary: str, config_dir: str, timeout: float):
    with subprocess.Popen(
        [binary, "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, shell=False,
        env=environment(home=config_dir, extra={"CODEX_HOME": config_dir}),
    ) as proc:
        try:
            rpc = _RPC(proc, timeout)
            rpc.send({"id": 1, "method": "initialize", "params": {
                "clientInfo": {"name": "corral-quota", "version": "1"},
            }})
            rpc.result(1)
            rpc.send({"method": "initialized"})
            rpc.send({"id": 2, "method": "account/rateLimits/read", "params": None})
            return rpc.result(2)
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


def _event(raw):
    if not isinstance(raw, dict):
        return None, None
    payload = raw.get("payload") if raw.get("type") == "event_msg" else raw
    if not isinstance(payload, dict) or payload.get("type") != "token_count":
        return None, None
    return payload.get("rate_limits", payload.get("rateLimits")), raw.get("timestamp")


def _latest_rollout(root: Path, now):
    def candidates():
        for path in root.glob("**/rollout-*.jsonl"):
            try:
                if not path.is_symlink() and path.is_file() and path.resolve().is_relative_to(root):
                    yield path.stat().st_mtime, path
            except (OSError, RuntimeError):
                continue

    best = None
    for mtime, path in sorted(candidates(), reverse=True):
        try:
            with path.open("rb") as handle:
                size = handle.seek(0, os.SEEK_END)
                handle.seek(max(0, size - _FALLBACK_TAIL_BYTES))
                data = handle.read(_FALLBACK_TAIL_BYTES)
            start = 0 if size <= _FALLBACK_TAIL_BYTES else data.find(b"\n") + 1
            for line in reversed(data[start:].splitlines()):
                try:
                    limits, stamp = _event(load_json(line, limit=MAX_RESPONSE_BYTES))
                    if limits is None:
                        continue
                    at = timestamp(stamp if stamp is not None else epoch(mtime))
                    if at > now or (best is not None and at <= best[0]):
                        continue
                    readings = _buckets(limits)
                    if readings:
                        best = at, readings
                except QuotaError:
                    continue
        except OSError:
            continue
    return best


class CodexAppServer(WindowProvider):
    def source(self) -> tuple:
        return (
            "codex-app-server",
            self.options["binary"],
            self.options["config_dir"],
            self.options.get("sessions_dir"),
        )

    def _record(self, diagnostic: str | None) -> None:
        """Remember the live poll's outcome for `check --json`; never block a reading on it."""
        if self.store is None:
            return
        try:
            self.store.record_poll(self.source(), self.now, diagnostic)
        except Exception:  # noqa: BLE001 - status is best-effort
            pass

    def probe(self) -> Diagnostic | None:
        if not binary_ready(self.options["binary"]) or not Path(self.options["config_dir"]).is_dir():
            return Diagnostic.UNAVAILABLE
        return None

    def collect(self) -> list[dict]:
        try:
            problem = self.probe()
            if problem is not None:
                raise CollectorError(problem)
            raw = _read_live(
                self.options["binary"], self.options["config_dir"], self.timeout,
            )
            readings = _buckets(raw)
            if not readings:
                raise CollectorError(Diagnostic.NO_QUOTA_DATA)
            rows = self.readings(readings, reset_credits=_reset_credits(raw, self.now))
            self._record(next((r["diagnostic"] for r in rows if r["diagnostic"] is not None), None))
            return rows
        except CollectorError as exc:
            code = exc.code
        except OSError:
            code = Diagnostic.UNAVAILABLE
        except QuotaError:
            code = Diagnostic.PARSE_ERROR
        self._record(code.value)
        config_dir = Path(self.options["config_dir"])
        configured = self.options.get("sessions_dir")
        try:
            root = Path(configured) if configured else (config_dir / "sessions").resolve()
            best = _latest_rollout(root, self.now) if configured or root.is_relative_to(config_dir) else None
        except (OSError, RuntimeError):
            best = None
        if best is not None:
            at, readings = best
            return self.readings(readings, at=at, cached=True, diagnostic=code)
        return self.failure(code)
