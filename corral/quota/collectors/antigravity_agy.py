"""Antigravity quota buckets, without carrying provider labels into the Store."""

import re
from pathlib import Path

from corral.quota.collectors.base import CollectorError, WindowProvider, window
from corral.quota.collectors.transport import binary_ready, environment, local_json, provider_reset
from corral.quota.schema import WINDOW_MINUTES, Diagnostic, QuotaError, number

_HORIZONS = ("weekly", "monthly", "daily", "5h")


def _slug(name: str) -> str:
    return re.sub("[^a-z0-9]+", "-", name.lower()).strip("-")


def _parse(data):
    if not isinstance(data, dict) or not isinstance(data.get("status"), str):
        raise QuotaError("invalid Antigravity envelope")
    if data["status"] != "SUCCESS":
        raise CollectorError(Diagnostic.UNAVAILABLE)
    command = data.get("command")
    payload = command.get("data") if isinstance(command, dict) else None
    groups = payload.get("groups") if isinstance(payload, dict) else None
    if not isinstance(groups, list):
        raise QuotaError("invalid Antigravity quota groups")
    readings = []
    for group in groups:
        if not isinstance(group, dict) or not isinstance(group.get("buckets"), list):
            raise QuotaError("invalid Antigravity quota group")
        group_name = group.get("name")
        for item in group["buckets"]:
            if not isinstance(item, dict):
                raise QuotaError("invalid Antigravity quota bucket")
            if item.get("disabled") is True:
                continue
            ident = item.get("id")
            raw_window = item.get("window")
            if not isinstance(ident, str) and not isinstance(raw_window, str):
                raise QuotaError("unidentified Antigravity bucket")
            key = raw_window or ident
            if not isinstance(key, str):
                raise QuotaError("invalid Antigravity window")
            label = next((label for label in _HORIZONS if key == label or key.endswith("-" + label)), key)
            pct = number(item.get("remaining_fraction"))
            reset = item.get("reset_time")
            # An idle group reports no reset (null, or an epoch placeholder): unknown, not invalid.
            if not 0 <= pct <= 1 or not (reset is None or isinstance(reset, str)):
                raise QuotaError("invalid Antigravity quota reading")
            selectors = [ident] if isinstance(ident, str) else []
            if isinstance(group_name, str):
                selectors.append(f"{_slug(group_name)}/{label}")
            readings.append(window(
                tuple(selectors), label, round((1 - pct) * 100, 2), provider_reset(reset),
                WINDOW_MINUTES.get(label), item.get("provider_exhausted"),
            ))
    return readings


class AntigravityAgy(WindowProvider):
    def probe(self) -> Diagnostic | None:
        if not binary_ready(self.options["binary"]) or not Path(self.options["home"]).is_dir():
            return Diagnostic.UNAVAILABLE
        return None

    def collect(self) -> list[dict]:
        try:
            problem = self.probe()
            if problem is not None:
                return self.failure(problem)
            raw = local_json(
                [self.options["binary"], "-p", "/quota", "--output-format", "json"],
                environment(home=self.options["home"], extra={"AGY_CLI_DISABLE_AUTO_UPDATE": "true"}),
                self.timeout,
            )
            return self.readings(_parse(raw))
        except CollectorError as exc:
            return self.failure(exc.code)
        except QuotaError:
            return self.failure(Diagnostic.PARSE_ERROR)
