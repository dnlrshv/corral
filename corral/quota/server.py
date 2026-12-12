"""Private HTTP aggregation for quota observations and refusals."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import socket
import sqlite3
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

from corral.quota.aging import Aging, snapshot
from corral.quota.collectors.transport import usable_bearer
from corral.quota.config import AggregatorConfig, QuotaConfig
from corral.quota.display import display
from corral.quota.endpoint import bind_host, bind_port, loopback
from corral.quota.schema import (
    SCHEMA_VERSION, UTC, QuotaError, fields, iso, load_json, safe_alias, timestamp,
)
from corral.quota.schema import validate_observation, validate_refusal
from corral.quota.store import NonMonotonicObservation, QuotaStore
from corral.quota.wire import MAX_BATCH, MAX_BODY, PREFIX


MAX_CLOCK_SKEW = timedelta(minutes=10)


def _digest(token: str) -> bytes:
    return hashlib.sha256(token.encode("ascii")).digest()


def _token_from_env(name: str) -> bytes:
    value = os.environ.get(name)
    if not usable_bearer(value):
        raise QuotaError("aggregator_token_missing_or_invalid")
    return _digest(value)


class _Auth:
    def __init__(self, config: AggregatorConfig):
        self.reader = _token_from_env(config.read_token_env) if config.read_token_env else None
        self.writers = tuple((_token_from_env(writer.token_env), writer.pools)
                             for writer in config.writers.values())
        self.digests = [digest for digest, _ in self.writers]
        if self.reader is not None:
            self.digests.append(self.reader)
        if len(self.digests) != len(set(self.digests)):
            raise QuotaError("aggregator_tokens_must_be_distinct")

    def identifies_reader(self, digest: bytes | None) -> bool:
        return (self.reader is not None and digest is not None
                and hmac.compare_digest(self.reader, digest))

    def writer_scope(self, digest: bytes | None) -> frozenset[str] | None:
        scope = None
        if digest is not None:
            for expected, pools in self.writers:
                if hmac.compare_digest(expected, digest):
                    scope = pools
        return scope

    def check_aliases(self, *aliases: str | None) -> None:
        # Do not persist a credential pasted into a field that otherwise looks like an alias.
        for alias in aliases:
            if alias is not None and self._has_digest(_digest(alias)):
                raise QuotaError("credential used as an alias")

    def _has_digest(self, digest: bytes) -> bool:
        found = False
        for key in self.digests:
            found |= hmac.compare_digest(digest, key)
        return found


class _RequestError(Exception):
    def __init__(self, status: int, code: str):
        self.status, self.code = status, code


class _Server(ThreadingHTTPServer):
    def __init__(self, host, port, config, store, now, auth):
        if ":" in host:
            self.address_family = socket.AF_INET6
        self.config, self.store, self.now, self.auth = config, store, now, auth
        self.aging = Aging.from_engine(config.engine)
        super().__init__((host, port), _Handler)

    def handle_error(self, request, client_address):
        # Neither request data nor exception traces belong on the console.
        pass


def create_server(config: QuotaConfig, store: QuotaStore, *, bind: str | None = None,
                  port: int | None = None, now=lambda: datetime.now(UTC)) -> ThreadingHTTPServer:
    settings = config.aggregator
    host = bind_host(settings.bind if bind is None else bind)
    port = bind_port(settings.port if port is None else port)
    if not loopback(host) and not (settings.read_token_env and settings.writers):
        raise QuotaError("non_loopback_requires_read_token_and_writer")
    auth = _Auth(settings)
    try:
        return _Server(host, port, config, store, now, auth)
    except OSError:
        raise QuotaError("aggregator_bind_failed") from None


class _Handler(BaseHTTPRequestHandler):
    server: _Server
    timeout = 10

    def log_message(self, format, *args):
        pass

    def send_error(self, code, message=None, explain=None):
        self._send(code, {"error": {414: "request_target_too_long", 431: "headers_too_large",
                                   501: "method_not_supported"}.get(code, "invalid_request")})

    def do_GET(self):
        self._request()

    def do_POST(self):
        self._request()

    def _send(self, status: int, value: dict | str) -> None:
        self.close_connection = True
        if isinstance(value, str):
            raw, content_type = value.encode("utf-8"), "text/plain; charset=utf-8"
        else:
            raw, content_type = json.dumps(value, allow_nan=False).encode("utf-8"), "application/json"
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        if status == 401:
            self.send_header("WWW-Authenticate", "Bearer")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(raw)

    def _request(self) -> None:
        try:
            status, result = self._route()
        except _RequestError as exc:
            status, result = exc.status, {"error": exc.code}
        except TimeoutError:
            status, result = 408, {"error": "request_timeout"}
        except sqlite3.Error:
            status, result = 503, {"error": "store_unavailable"}
        except Exception:
            status, result = 500, {"error": "internal_error"}
        try:
            self._send(status, result)
        except (TypeError, ValueError, OverflowError, RecursionError):
            self._send(500, {"error": "internal_error"})

    def _authorization(self) -> bytes | None:
        headers = self.headers.get_all("Authorization", [])
        if len(headers) == 1:
            scheme, _, token = headers[0].partition(" ")
            if scheme.lower() == "bearer" and usable_bearer(token):
                return _digest(token)
        return None

    def _route(self) -> tuple[int, dict | str]:
        path, _, query = self.path.partition("?")
        auth = self.server.auth
        digest = self._authorization()
        if self.command == "POST":
            scope = auth.writer_scope(digest)
            if scope is None:
                raise _RequestError(401, "unauthorized")
            if path == PREFIX + "/observations":
                return 200, self._observations(self._body(), scope)
            if path == PREFIX + "/refusals":
                return 200, self._refusal(self._body(), scope)
        else:
            reader = auth.identifies_reader(digest)
            if path == PREFIX + "/healthz":
                return 200, self._health(reader)
            if auth.reader is not None and not reader:
                raise _RequestError(401, "unauthorized")
            if path == PREFIX + "/snapshot":
                return 200, snapshot(self.server.config, self.server.store, self.server.now())
            if path == PREFIX + "/display":
                return 200, self._display(query)
            if path == PREFIX + "/advice":
                return 200, self._advice(query)
        raise _RequestError(404, "not_found")

    def _body(self):
        if self.headers.get_all("Transfer-Encoding"):
            raise _RequestError(400, "unsupported_transfer_encoding")
        lengths = self.headers.get_all("Content-Length", [])
        if not lengths:
            raise _RequestError(411, "length_required")
        if len(lengths) != 1 or not (lengths[0].isascii() and lengths[0].isdecimal()):
            raise _RequestError(400, "invalid_content_length")
        digits = lengths[0].lstrip("0") or "0"
        if len(digits) > len(str(MAX_BODY)) or int(digits) > MAX_BODY:
            # Read and discard a modestly oversized body so the client receives the 413
            # instead of a connection reset; anything larger is cut off unread.
            if len(digits) <= len(str(MAX_BODY)) + 1 and int(digits) <= 4 * MAX_BODY:
                remaining = int(digits)
                while remaining > 0:
                    chunk = self.rfile.read(min(remaining, 65536))
                    if not chunk:
                        break
                    remaining -= len(chunk)
            raise _RequestError(413, "body_too_large")
        types = self.headers.get_all("Content-Type", [])
        if len(types) != 1 or types[0].partition(";")[0].strip().lower() != "application/json":
            raise _RequestError(415, "unsupported_content_type")
        length = int(digits)
        raw = self.rfile.read(length)
        try:
            if len(raw) != length:
                raise QuotaError("incomplete quota payload")
            return load_json(raw, limit=MAX_BODY)
        except QuotaError:
            raise _RequestError(400, "invalid_json") from None

    def _observations(self, body, scope: frozenset[str]) -> dict:
        batch = body if isinstance(body, list) else [body]
        if len(batch) > MAX_BATCH:
            raise _RequestError(413, "batch_too_large")
        accepted = duplicates = 0
        rejected = []
        for index, value in enumerate(batch):
            if (isinstance(value, dict) and isinstance(value.get("pool"), str)
                    and value["pool"] not in scope):
                rejected.append({"index": index, "code": "pool_not_permitted"})
                continue
            try:
                row = validate_observation(value)
                if timestamp(row["observed_at"]) > self.server.now() + MAX_CLOCK_SKEW:
                    raise QuotaError("observation is from the future")
                pool = self.server.config.pools[row["pool"]]
                ids = {constraint["id"] for constraint in row["constraints"]}
                self.server.auth.check_aliases(row["pool"], row["collector"], *ids)
                if pool.kind != row["kind"] or not ids <= set(pool.constraints):
                    raise QuotaError("observation conflicts with pool configuration")
                if self.server.store.append_observation(row, allow_duplicate=True):
                    accepted += 1
                else:
                    duplicates += 1
            except NonMonotonicObservation:
                rejected.append({"index": index, "code": "non_monotonic_observed_at"})
            except QuotaError:
                rejected.append({"index": index, "code": "invalid_observation"})
        return {"accepted": accepted, "duplicates": duplicates, "rejected": rejected}

    def _refusal(self, body, scope: frozenset[str]) -> dict:
        try:
            row = fields(body, {"pool", "constraint", "until"})
            pool = safe_alias(row["pool"])
            if pool not in scope:
                raise _RequestError(403, "pool_not_permitted")
            row = validate_refusal({**row, "schema_version": SCHEMA_VERSION,
                                    "observed_at": iso(self.server.now())})
            self.server.auth.check_aliases(pool, row["constraint"])
            if row["constraint"] not in self.server.config.pools[pool].constraints:
                raise QuotaError("constraint is not configured for pool")
            return {"accepted": self.server.store.append_refusal(row)}
        except ValueError:
            raise _RequestError(400, "invalid_refusal") from None

    def _health(self, reader: bool) -> dict:
        now = self.server.now()
        labelled = (self.server.aging.safe_snapshot(row, now)
                    for row in self.server.store.latest_per_collector_pool()
                    if row["pool"] in self.server.config.pools)
        rows = [row for row in labelled if row is not None]
        ages = [row["age_seconds"] for row in rows]
        result = {"collector_count": len({row["collector"] for row in rows}),
                  "pool_count": len({row["pool"] for row in rows}), "pair_count": len(rows),
                  "newest_age_seconds": min(ages, default=None),
                  "oldest_age_seconds": max(ages, default=None)}
        if reader:
            result["observations"] = [
                {key: row[key] for key in ("collector", "pool", "observed_at", "age_seconds", "effective_confidence")}
                for row in rows
            ]
        return result

    def _display(self, query: str) -> dict:
        try:
            args = parse_qs(query, max_num_fields=2, keep_blank_values=True, errors="strict")
            if args.keys() - {"all"} or any(len(v) != 1 for v in args.values()):
                raise ValueError
            all_arg = args.get("all", ["0"])[0]
            if all_arg not in {"0", "1", "false", "true"}:
                raise ValueError
        except ValueError:
            raise _RequestError(400, "invalid_query") from None
        return display(
            self.server.config, self.server.store, self.server.now(),
            all_pools=all_arg in {"1", "true"},
        )

    def _advice(self, query: str) -> dict | str:
        try:
            args = parse_qs(query, max_num_fields=4, keep_blank_values=True, errors="strict")
            if args.keys() - {"role", "context", "repo", "format"} or any(len(v) != 1 for v in args.values()):
                raise ValueError
            fmt = args.get("format", ["json"])[0]
            if fmt not in {"json", "text"}:
                raise ValueError
            options = {key: safe_alias(value) if (value := args.get(key, [""])[0]) else None
                       for key in ("role", "context", "repo")}
            self.server.auth.check_aliases(*options.values())
        except ValueError:
            raise _RequestError(400, "invalid_query") from None
        from corral.quota.advice import advise, render_text

        # Stateless: HTTP advice is not damped against earlier calls (the CLI is).
        result = advise(self.server.store, self.server.config, self.server.now(), **options)
        return result if fmt == "json" else render_text(result) + "\n"
