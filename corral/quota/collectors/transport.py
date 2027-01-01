"""Bounded local I/O and redirect-free provider HTTP."""

from __future__ import annotations

import os
import re
import select
import shutil
import ssl
import subprocess
import time
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, HTTPSHandler, ProxyHandler, Request, build_opener

from corral.quota.collectors.base import CollectorError
from corral.quota.schema import UTC, Diagnostic, QuotaError, iso, load_json, number, timestamp

MAX_RESPONSE_BYTES = 256 * 1024
SECURITY_BIN = "/usr/bin/security"
_AUTH_ERRORS = {401, 403}
_RATE_LIMITED = 429
_AUTH_BACKOFF = timedelta(hours=1)
_RETRY_MIN = 15 * 60
_RETRY_MAX = 6 * 3600
_CA_BUNDLE = Path("/etc/ssl/cert.pem")
_BEARER = re.compile(r"[a-zA-Z0-9._~+/-]+=*")


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _tls_context() -> ssl.SSLContext:
    context = ssl.create_default_context()
    if not context.get_ca_certs() and _CA_BUNDLE.is_file():
        context.load_verify_locations(cafile=str(_CA_BUNDLE))
    return context


def direct_opener(*, tls: bool = True):
    """Ignore ambient proxies and do not follow redirects, even to the same origin."""
    handlers = [ProxyHandler({}), _NoRedirect()]
    if tls:
        handlers.append(HTTPSHandler(context=_tls_context()))
    return build_opener(*handlers)


def retry_after(exc: HTTPError, now: datetime) -> timedelta:
    raw = exc.headers.get("Retry-After", "") if exc.headers is not None else ""
    try:
        seconds = int(raw) if raw.isascii() and raw.isdecimal() else (
            parsedate_to_datetime(raw) - now
        ).total_seconds()
    except (ValueError, TypeError, OverflowError):
        seconds = _AUTH_BACKOFF.total_seconds()
    return timedelta(seconds=min(max(seconds, _RETRY_MIN), _RETRY_MAX))


def http_json(url: str, credential: str, timeout: float, at: datetime, headers: dict | None = None):
    """GET a fixed caller-owned provider endpoint. Never use ambient proxies or redirects."""
    if not usable_bearer(credential):
        raise CollectorError(Diagnostic.NO_CREDENTIAL)
    request = Request(url, headers={**(headers or {}), "Authorization": f"Bearer {credential}"})
    try:
        opener = direct_opener()
        with opener.open(request, timeout=timeout) as response:
            raw = response.read(MAX_RESPONSE_BYTES + 1)
    except HTTPError as exc:
        try:
            if exc.code in _AUTH_ERRORS:
                raise CollectorError(Diagnostic.AUTH_EXPIRED, _AUTH_BACKOFF) from None
            if exc.code == _RATE_LIMITED:
                raise CollectorError(Diagnostic.RATE_LIMITED, retry_after(exc, at)) from None
            raise CollectorError(Diagnostic.UNAVAILABLE) from None
        finally:
            exc.close()
    except (TimeoutError, URLError) as exc:
        timed_out = isinstance(exc, TimeoutError) or isinstance(getattr(exc, "reason", None), TimeoutError)
        raise CollectorError(Diagnostic.TIMEOUT if timed_out else Diagnostic.UNAVAILABLE) from None
    except (OSError, HTTPException):
        raise CollectorError(Diagnostic.UNAVAILABLE) from None
    try:
        return load_json(raw, limit=MAX_RESPONSE_BYTES)
    except QuotaError:
        raise CollectorError(Diagnostic.PARSE_ERROR) from None


def usable_bearer(value: object) -> bool:
    return isinstance(value, str) and len(value) <= 8192 and bool(_BEARER.fullmatch(value))


def environment(*, home: str | None = None, auth_env: str | None = None,
                extra: dict[str, str] | None = None) -> dict[str, str]:
    names = ("PATH", "HOME", "LANG") + ((auth_env,) if auth_env else ())
    env = {key: os.environ[key] for key in names if key in os.environ}
    if home is not None:
        env["HOME"] = home
    env.update(extra or {})
    return env


def binary_ready(binary: str) -> bool:
    return shutil.which(binary, path=os.environ.get("PATH", os.defpath)) is not None


def local_output(argv: list[str], env: dict[str, str], timeout: float, *,
                 stderr: int = subprocess.DEVNULL) -> bytes:
    deadline = time.monotonic() + timeout
    try:
        with subprocess.Popen(
            argv, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=stderr, shell=False,
        ) as proc:
            try:
                output = bytearray()
                while chunk := read_chunk(proc.stdout, deadline):
                    output.extend(chunk)
                    if len(output) > MAX_RESPONSE_BYTES:
                        raise CollectorError(Diagnostic.PARSE_ERROR)
                if proc.wait(timeout=max(0, deadline - time.monotonic())) != 0:
                    raise CollectorError(Diagnostic.UNAVAILABLE)
                return bytes(output)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
    except subprocess.TimeoutExpired:
        raise CollectorError(Diagnostic.TIMEOUT) from None
    except OSError:
        raise CollectorError(Diagnostic.UNAVAILABLE) from None


def read_chunk(stdout, deadline: float) -> bytes:
    remaining = deadline - time.monotonic()
    if remaining <= 0 or not select.select([stdout], [], [], remaining)[0]:
        raise CollectorError(Diagnostic.TIMEOUT)
    return os.read(stdout.fileno(), 8192)


def local_json(argv: list[str], env: dict[str, str], timeout: float):
    try:
        return load_json(local_output(argv, env, timeout), limit=MAX_RESPONSE_BYTES)
    except QuotaError:
        raise CollectorError(Diagnostic.PARSE_ERROR) from None


def keychain_bytes(service: str, timeout: float) -> bytes:
    """Read a generic password item from the macOS login keychain."""
    if not binary_ready(SECURITY_BIN):
        raise CollectorError(Diagnostic.UNAVAILABLE)
    try:
        return local_output(
            [SECURITY_BIN, "find-generic-password", "-s", service, "-w"],
            environment(), timeout,
        )
    except CollectorError as exc:
        if exc.code != Diagnostic.UNAVAILABLE:
            raise
        raise CollectorError(Diagnostic.NO_CREDENTIAL) from None


def keychain_secret(service: str, timeout: float) -> str:
    """Read a UTF-8 secret string from the macOS login keychain."""
    raw = keychain_bytes(service, timeout)
    try:
        secret = raw.decode("utf-8").strip()
    except UnicodeDecodeError:
        raise CollectorError(Diagnostic.PARSE_ERROR) from None
    if not secret:
        raise CollectorError(Diagnostic.NO_CREDENTIAL)
    return secret


def local_status(argv: list[str], env: dict[str, str], timeout: float) -> int | None:
    """Run a local status command discarding all output; return exit code or None on error."""
    try:
        with subprocess.Popen(
            argv, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, shell=False,
        ) as proc:
            try:
                return proc.wait(timeout=timeout)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
    except (subprocess.TimeoutExpired, OSError):
        return None


def epoch(value, unit: int = 1) -> str:
    try:
        return iso(datetime.fromtimestamp(number(value) / unit, tz=UTC))
    except (ValueError, OSError, OverflowError):
        raise QuotaError("invalid provider timestamp") from None


_UNSET_RESETS = ("1970-01-01T00:00:00Z", "1970-01-01T00:00:00+00:00", "1970-01-01T00:00:00.000Z")


def provider_reset(value) -> str | None:
    """A provider reset time, or None when the provider reports none.

    Some providers send the Unix epoch (0 or 1970-01-01T00:00:00Z) as a placeholder for an
    idle window with no scheduled reset; that means "unknown", not a timestamp."""
    if value is None or value == 0 or (isinstance(value, str) and value in _UNSET_RESETS):
        return None
    return iso(timestamp(value)) if isinstance(value, str) else epoch(value)
