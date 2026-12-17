"""DeepSeek and Moonshot balance endpoints, polled at most hourly."""

import os
from datetime import timedelta

from corral.quota.collectors.base import CollectorError, observation
from corral.quota.collectors.cached import CachedProvider
from corral.quota.collectors.transport import http_json, keychain_secret, usable_bearer
from corral.quota.schema import Diagnostic, QuotaError, number, validate_balance

_ENDPOINTS = {
    "deepseek": "https://api.deepseek.com/user/balance",
    "moonshot": "https://api.moonshot.ai/v1/users/me/balance",
}


def _amount(value) -> float:
    if isinstance(value, str):
        try:
            value = float(value)
        except ValueError:
            raise QuotaError("invalid balance amount") from None
    return number(value)


def _deepseek(data: dict) -> dict:
    infos = data.get("balance_infos")
    if not isinstance(infos, list) or any(not isinstance(item, dict) for item in infos):
        raise QuotaError("invalid DeepSeek balance response")
    if not infos:
        raise CollectorError(Diagnostic.NO_QUOTA_DATA)
    info = next((item for item in infos if item.get("currency") == "USD"), infos[0])
    spend = info.get("mtd_spend")
    return validate_balance({
        "amount": _amount(info.get("total_balance")), "currency": info.get("currency"),
        "mtd_spend": _amount(spend) if spend is not None else None,
    })


def _moonshot(data: dict) -> dict:
    info = data.get("data")
    if not isinstance(info, dict):
        raise QuotaError("invalid Moonshot balance response")
    spend = info.get("mtd_spend")
    return validate_balance({
        "amount": _amount(info.get("available_balance")), "currency": "USD",
        "mtd_spend": _amount(spend) if spend is not None else None,
    })


class MeteredBalance(CachedProvider):
    interval = timedelta(hours=1)

    def source(self) -> tuple:
        if "keychain_service" in self.options:
            credential = f"keychain:{self.options['keychain_service']}"
        else:
            credential = self.options["auth_env"]
        return "metered-balance", self.options["adapter"], credential

    def _credential(self) -> str:
        if "keychain_service" in self.options:
            value = keychain_secret(self.options["keychain_service"], self.timeout)
        else:
            value = os.environ.get(self.options["auth_env"], "").strip()
        if not usable_bearer(value):
            raise CollectorError(Diagnostic.NO_CREDENTIAL)
        return value

    def probe(self) -> Diagnostic | None:
        try:
            self._credential()
        except CollectorError as exc:
            return exc.code
        return None

    def fetch(self) -> dict:
        adapter = self.options["adapter"]
        data = http_json(_ENDPOINTS[adapter], self._credential(), self.timeout, self.now)
        if not isinstance(data, dict):
            raise QuotaError("invalid metered balance response")
        return (_deepseek if adapter == "deepseek" else _moonshot)(data)

    def render(self, data: dict, *, cached: bool, at) -> list[dict]:
        return [observation(pool, at, confidence="cached" if cached else "live", balance=data)
                for pool in self.pools]
