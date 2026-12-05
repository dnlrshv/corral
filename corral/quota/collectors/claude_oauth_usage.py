"""Claude Code OAuth subscription usage."""

from dataclasses import asdict
from datetime import timedelta
from pathlib import Path

from corral.quota.collectors.base import CollectorError, Window, WindowProvider, window
from corral.quota.collectors.cached import CachedProvider
from corral.quota.collectors.transport import (
    MAX_RESPONSE_BYTES, binary_ready, environment, http_json, local_output, provider_reset,
    usable_bearer,
)
from corral.quota.schema import WINDOW_MINUTES, Diagnostic, QuotaError, load_json, number

USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
_SECURITY = "/usr/bin/security"
_WINDOWS = {"five_hour": "5h", "seven_day": "weekly"}


class ClaudeOAuthUsage(CachedProvider, WindowProvider):
    interval = timedelta(minutes=5)

    def source(self) -> tuple:
        return "claude-oauth-usage", self.options.get("config_dir"), self.options.get("keychain_service")

    def _credential(self) -> str:
        try:
            if "config_dir" in self.options:
                root = Path(self.options["config_dir"])
                path = root / ".credentials.json"
                if not path.resolve().is_relative_to(root):
                    raise CollectorError(Diagnostic.NO_CREDENTIAL)
                with path.open("rb") as handle:
                    raw = handle.read(MAX_RESPONSE_BYTES + 1)
            else:
                if not binary_ready(_SECURITY):
                    raise CollectorError(Diagnostic.UNAVAILABLE)
                try:
                    raw = local_output(
                        [_SECURITY, "find-generic-password", "-s", self.options["keychain_service"], "-w"],
                        environment(), self.timeout,
                    )
                except CollectorError as exc:
                    if exc.code != Diagnostic.UNAVAILABLE:
                        raise
                    raise CollectorError(Diagnostic.NO_CREDENTIAL) from None
            data = load_json(raw, limit=MAX_RESPONSE_BYTES)
        except OSError:
            raise CollectorError(Diagnostic.NO_CREDENTIAL) from None
        except (QuotaError, RuntimeError):
            raise CollectorError(Diagnostic.PARSE_ERROR) from None
        record = data.get("claudeAiOauth") if isinstance(data, dict) else None
        if not isinstance(record, dict) or not usable_bearer(record.get("accessToken")):
            raise CollectorError(Diagnostic.NO_CREDENTIAL)
        scopes = record.get("scopes")
        if scopes is not None and (not isinstance(scopes, list) or "user:profile" not in scopes):
            raise CollectorError(Diagnostic.AUTH_EXPIRED)
        expiry = record.get("expiresAt")
        if expiry is not None:
            try:
                if number(expiry) / 1000 <= self.now.timestamp():
                    raise CollectorError(Diagnostic.AUTH_EXPIRED)
            except QuotaError:
                raise CollectorError(Diagnostic.PARSE_ERROR) from None
        return record["accessToken"]

    def probe(self) -> Diagnostic | None:
        try:
            self._credential()
        except CollectorError as exc:
            return exc.code
        return None

    def fetch(self) -> dict:
        data = http_json(
            USAGE_URL, self._credential(), self.timeout, self.now,
            {"anthropic-beta": "oauth-2025-04-20"},
        )
        if not isinstance(data, dict):
            raise QuotaError("invalid Claude response")
        readings = []
        invalid = False
        for key, label in _WINDOWS.items():
            raw = data.get(key)
            if raw is None:
                continue
            try:
                if not isinstance(raw, dict):
                    raise QuotaError("invalid Claude quota window")
                # The usage API reports utilization in percent (0-100). A reading of
                # 1.0 means 1%, not 100%: never rescale small values as fractions.
                pct = number(raw.get("utilization"))
                if not 0 <= pct <= 100:
                    raise QuotaError("invalid Claude utilization")
                readings.append(window(
                    (key, label), label, round(pct, 2), provider_reset(raw.get("resets_at")),
                    WINDOW_MINUTES[label], raw.get("provider_exhausted"),
                ))
            except QuotaError:
                invalid = True
        if not readings:
            raise CollectorError(Diagnostic.PARSE_ERROR if invalid else Diagnostic.NO_QUOTA_DATA)
        return {"windows": [asdict(item) for item in readings]}

    def render(self, data: dict, *, cached: bool, at) -> list[dict]:
        return self.readings([Window(**item) for item in data["windows"]], at=at, cached=cached)
