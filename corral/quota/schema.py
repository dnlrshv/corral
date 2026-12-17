"""The bounded, provider-neutral quota wire format."""

from __future__ import annotations

import json
import math
import re
from datetime import datetime, timezone
from enum import Enum
from typing import Any

from corral.redaction import check_outbound_safe

SCHEMA_VERSION = 1
MAX_OBSERVATION_BYTES = 16 * 1024
MAX_ITEMS = 128
MAX_RESET_EXPIRIES = 16
MAX_RESET_COUNT = 2**31 - 1
KINDS = {"subscription", "metered", "rate_limit_only"}
CONFIDENCES = ("live", "cached", "estimated", "stale", "unknown")
WINDOW_MINUTES = {"5h": 300, "daily": 1440, "weekly": 10080}
UTC = timezone.utc
_TIMESTAMP = re.compile(
    r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|[+-]\d\d:\d\d)",
    re.ASCII,
)
_ALIAS = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:/-]{0,127}")
_PRIVATE_ID = re.compile(
    r"(?i)(?:^|[/:])(?:org[-_][a-z0-9]{16,}|[a-f0-9]{24,}|"
    r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12})(?:$|[/:])"
)
_OPAQUE = re.compile(r"[A-Za-z0-9_-]{24,}")


class Diagnostic(str, Enum):
    AUTH_EXPIRED = "auth_expired"
    NO_CREDENTIAL = "no_credential"
    RATE_LIMITED = "rate_limited"
    PARSE_ERROR = "parse_error"
    UNAVAILABLE = "unavailable"
    TIMEOUT = "timeout"
    NO_QUOTA_DATA = "no_quota_data"


class QuotaError(ValueError):
    """Validation error with a fixed message safe for CLI output."""


def safe_alias(value: Any) -> str:
    if (
        not isinstance(value, str)
        or not _ALIAS.fullmatch(value)
        or _PRIVATE_ID.search(value)
        or check_outbound_safe(value)
        or any(
            any(c.isupper() for c in word)
            and any(c.islower() for c in word)
            and any(c.isdigit() for c in word)
            for word in _OPAQUE.findall(value)
        )
    ):
        raise QuotaError("expected a non-credential alias")
    return value


def timestamp(value: Any) -> datetime:
    if not isinstance(value, str) or not _TIMESTAMP.fullmatch(value):
        raise QuotaError("expected a timezone-qualified ISO timestamp")
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)
    except (ValueError, OverflowError):
        raise QuotaError("invalid timestamp") from None
    # Bounded so date arithmetic downstream (epoch rounding, rollover) cannot overflow.
    if not 2000 <= moment.year <= 2200:
        raise QuotaError("timestamp out of range")
    return moment


def iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def number(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise QuotaError("expected a finite number")
    try:
        result = float(value)
    except OverflowError:
        raise QuotaError("expected a finite number") from None
    if not math.isfinite(result):
        raise QuotaError("expected a finite number")
    return result


def fields(value: Any, required: set[str], optional: set[str] = frozenset()) -> dict:
    if not isinstance(value, dict) or not required <= value.keys() <= required | optional:
        raise QuotaError("missing or unknown fields")
    return value


def _bounded(value: Any) -> None:
    try:
        encoded = json.dumps(value, allow_nan=False, ensure_ascii=False, separators=(",", ":"))
        size = len(encoded.encode("utf-8"))
    except (ValueError, TypeError, RecursionError, OverflowError):
        raise QuotaError("invalid JSON payload") from None
    if size > MAX_OBSERVATION_BYTES:
        raise QuotaError("quota payload exceeds the size limit")


def validate_constraint(value: Any) -> dict:
    row = fields(value, {"id", "pct_used", "resets_at", "window_minutes"},
                 {"provider_exhausted", "used_percent_of_weekly"})
    pct = number(row["pct_used"])
    if not 0 <= pct <= 100:
        raise QuotaError("pct_used must be within 0..100")
    window = row["window_minutes"]
    if window is not None and (type(window) is not int or not 0 < window <= 2**31 - 1):
        raise QuotaError("invalid window_minutes")
    reset = row["resets_at"]
    result = {
        "id": safe_alias(row["id"]), "pct_used": pct,
        "resets_at": iso(timestamp(reset)) if reset is not None else None,
        "window_minutes": window,
    }
    if "provider_exhausted" in row:
        if type(row["provider_exhausted"]) is not bool:
            raise QuotaError("provider_exhausted must be a boolean")
        if row["provider_exhausted"] and reset is None:
            raise QuotaError("provider exhaustion requires a reset timestamp")
        result["provider_exhausted"] = row["provider_exhausted"]
    if "used_percent_of_weekly" in row:
        result["used_percent_of_weekly"] = weekly_share(row["used_percent_of_weekly"])
    return result


def weekly_share(value: Any) -> float:
    share = number(value)
    if not 0 <= share <= 100:
        raise QuotaError("used_percent_of_weekly must be within 0..100")
    return share


def validate_balance(value: Any) -> dict:
    row = fields(value, {"amount", "currency", "mtd_spend"})
    currency = row["currency"]
    if not isinstance(currency, str) or not re.fullmatch(r"[A-Z]{3}", currency):
        raise QuotaError("invalid balance currency")
    spend = None if row["mtd_spend"] is None else number(row["mtd_spend"])
    if spend is not None and spend < 0:
        raise QuotaError("mtd_spend must not be negative")
    return {"amount": number(row["amount"]), "currency": currency, "mtd_spend": spend}


def reset_count(value: Any) -> int:
    if type(value) is not int or not 0 <= value <= MAX_RESET_COUNT:
        raise QuotaError("invalid reset credit count")
    return value


def validate_reset_credits(value: Any) -> dict:
    row = fields(value, {"available", "expires_at"})
    count = reset_count(row["available"])
    expires = row["expires_at"]
    if not isinstance(expires, list) or not len(expires) <= min(count, MAX_RESET_EXPIRIES):
        raise QuotaError("invalid reset credit expiries")
    return {"available": count, "expires_at": [iso(at) for at in sorted(map(timestamp, expires))]}


def validate_observation(value: Any, *, previous_observed_at: str | None = None) -> dict:
    """Validate and normalize a schema-v1 observation, without echoing input."""
    _bounded(value)
    row = fields(value, {
        "schema_version", "observed_at", "collector", "pool", "kind", "confidence",
        "diagnostic", "constraints", "balance",
    }, {"reset_credits"})
    if type(row["schema_version"]) is not int or row["schema_version"] != SCHEMA_VERSION:
        raise QuotaError("unsupported quota schema version")
    observed_at = timestamp(row["observed_at"])
    if previous_observed_at is not None and observed_at <= timestamp(previous_observed_at):
        raise QuotaError("observed_at must increase per pool")
    kind, confidence = row["kind"], row["confidence"]
    if not isinstance(kind, str) or kind not in KINDS:
        raise QuotaError("unknown pool kind")
    if confidence not in CONFIDENCES:
        raise QuotaError("unknown confidence")
    try:
        diagnostic = Diagnostic(row["diagnostic"]).value if row["diagnostic"] is not None else None
    except ValueError:
        raise QuotaError("unknown diagnostic code") from None
    if not isinstance(row["constraints"], list) or len(row["constraints"]) > MAX_ITEMS:
        raise QuotaError("invalid constraints list")
    constraints = [validate_constraint(item) for item in row["constraints"]]
    if len({item["id"] for item in constraints}) != len(constraints):
        raise QuotaError("duplicate constraint id")
    balance = row["balance"]
    if balance is not None:
        if kind != "metered":
            raise QuotaError("only metered pools can have a balance")
        balance = validate_balance(balance)
    if confidence == "unknown" and (constraints or balance is not None):
        raise QuotaError("unknown observations cannot include readings")
    if confidence != "unknown" and not constraints and balance is None:
        raise QuotaError("observation has no readings")
    normalized = {
        "schema_version": SCHEMA_VERSION, "observed_at": iso(observed_at),
        "collector": safe_alias(row["collector"]), "pool": safe_alias(row["pool"]),
        "kind": kind, "confidence": confidence, "diagnostic": diagnostic,
        "constraints": constraints, "balance": balance,
    }
    if "reset_credits" in row:
        normalized["reset_credits"] = validate_reset_credits(row["reset_credits"])
    return normalized


def validate_refusal(value: Any) -> dict:
    _bounded(value)
    row = fields(value, {"schema_version", "observed_at", "pool", "constraint", "until"})
    if type(row["schema_version"]) is not int or row["schema_version"] != SCHEMA_VERSION:
        raise QuotaError("unsupported quota schema version")
    observed, until = timestamp(row["observed_at"]), timestamp(row["until"])
    if until <= observed:
        raise QuotaError("refusal expiry must be after its record time")
    return {
        "schema_version": SCHEMA_VERSION, "observed_at": iso(observed), "until": iso(until),
        "pool": safe_alias(row["pool"]), "constraint": safe_alias(row["constraint"]),
    }


def load_json(raw: bytes | bytearray, *, limit: int) -> Any:
    """Decode bounded JSON, rejecting duplicate keys and non-JSON numeric constants."""
    def unique(pairs: list[tuple[str, Any]]) -> dict:
        result = {}
        for key, value in pairs:
            if key in result:
                raise QuotaError("duplicate JSON key")
            result[key] = value
        return result

    def invalid(_: str) -> None:
        raise QuotaError("invalid JSON number")

    if len(raw) > limit:
        raise QuotaError("quota payload exceeds the size limit")
    try:
        return json.loads(raw, object_pairs_hook=unique, parse_constant=invalid)
    except (ValueError, RecursionError):
        raise QuotaError("invalid JSON payload") from None
