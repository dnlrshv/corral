"""Read the local Bailian CLI token plan without accessing its OAuth files."""

import re
from pathlib import Path

from corral.quota.collectors.base import CollectorError, WindowProvider, window
from corral.quota.collectors.transport import binary_ready, environment, epoch, local_json
from corral.quota.schema import Diagnostic, QuotaError, number

_WINDOW = re.compile(r"per([1-9][0-9]{0,5})(Minute|Hour|Day|Week|Month)(?:Percentage|ResetTime)")
_UNITS = {"Minute": 1, "Hour": 60, "Day": 1440, "Week": 10080, "Month": None}
_LABELS = {(5, "Hour"): "5h", (1, "Day"): "daily", (1, "Week"): "weekly", (1, "Month"): "monthly"}


class AlibabaTokenPlan(WindowProvider):
    def probe(self) -> Diagnostic | None:
        if not binary_ready(self.options["binary"]) or not Path(self.options["home"]).is_dir():
            return Diagnostic.UNAVAILABLE
        return None

    def collect(self) -> list[dict]:
        try:
            problem = self.probe()
            if problem is not None:
                return self.failure(problem)
            data = local_json(
                [self.options["binary"], "usage", "token-plan", "--output", "json"],
                environment(home=self.options["home"], extra={"DO_NOT_TRACK": "1"}),
                self.timeout,
            )
            if not isinstance(data, dict) or type(data.get("hasQuotaData")) is not bool:
                raise QuotaError("invalid token plan response")
            if not data["hasQuotaData"]:
                return self.failure(Diagnostic.NO_QUOTA_DATA)
            readings = []
            windows = {(int(match[1]), match[2]) for key in data if (match := _WINDOW.fullmatch(key))}
            for length, unit in sorted(windows):
                key = f"per{length}{unit}"
                fraction = number(data.get(f"{key}Percentage"))
                if not 0 <= fraction <= 1:
                    raise QuotaError("invalid token plan fraction")
                minutes = _UNITS[unit]
                label = _LABELS.get((length, unit), f"{length}{unit.lower()}")
                readings.append(window(
                    (key, label), label, fraction * 100,
                    epoch(data.get(f"{key}ResetTime"), 1000),
                    minutes * length if minutes is not None else None,
                ))
            if not readings:
                raise QuotaError("missing token plan windows")
            return self.readings(readings)
        except CollectorError as exc:
            return self.failure(exc.code)
        except QuotaError:
            return self.failure(Diagnostic.PARSE_ERROR)
