"""A trusted local argv command that emits schema-v1 observations."""

import os

from corral.quota.collectors.base import CollectorError, Provider, observation
from corral.quota.collectors.transport import binary_ready, environment, local_json
from corral.quota.schema import MAX_ITEMS, Diagnostic, QuotaError, validate_observation


class Command(Provider):
    def probe(self) -> Diagnostic | None:
        if not binary_ready(self.options["argv"][0]):
            return Diagnostic.UNAVAILABLE
        name = self.options.get("auth_env")
        if name and not os.environ.get(name):
            return Diagnostic.NO_CREDENTIAL
        return None

    def collect(self) -> list[dict]:
        problem = self.probe()
        if problem is not None:
            return self.failure(problem)
        try:
            raw = local_json(
                list(self.options["argv"]), environment(auth_env=self.options.get("auth_env")),
                self.timeout,
            )
            items = raw if isinstance(raw, list) else [raw]
            if len(items) > MAX_ITEMS:
                raise QuotaError("too many quota observations")
            rows: dict[str, dict] = {}
            for item in items:
                row = validate_observation(item)
                if row["pool"] in rows:
                    raise QuotaError("duplicate command observation for pool")
                rows[row["pool"]] = row
            result = []
            for pool in self.pools:
                row = rows.get(pool.id)
                if row is None:
                    result.append(observation(
                        pool, self.now, confidence="unknown", diagnostic=Diagnostic.NO_QUOTA_DATA,
                    ))
                elif (
                    row["collector"] != pool.collector.name or row["kind"] != pool.kind
                    or not {item["id"] for item in row["constraints"]} <= set(pool.constraints)
                ):
                    raise QuotaError("command observation conflicts with pool configuration")
                else:
                    result.append(row)
            return result
        except CollectorError as exc:
            return self.failure(exc.code)
        except QuotaError:
            return self.failure(Diagnostic.PARSE_ERROR)
