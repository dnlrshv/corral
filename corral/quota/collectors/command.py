"""A trusted local argv command that emits schema-v1 observations."""

import os

from corral.quota.collectors.base import CollectorError, Provider, observation
from corral.quota.collectors.transport import binary_ready, environment, keychain_secret, local_json
from corral.quota.schema import MAX_ITEMS, Diagnostic, QuotaError, validate_observation

KEYCHAIN_AUTH_ENV = "CORRAL_API_KEY"


class Command(Provider):
    def _child_env(self) -> dict[str, str]:
        if not binary_ready(self.options["argv"][0]):
            raise CollectorError(Diagnostic.UNAVAILABLE)
        name = self.options.get("auth_env")
        if name:
            if not os.environ.get(name):
                raise CollectorError(Diagnostic.NO_CREDENTIAL)
            return environment(auth_env=name)
        service = self.options.get("keychain_service")
        if service:
            return environment(extra={KEYCHAIN_AUTH_ENV: keychain_secret(service, self.timeout)})
        return environment()

    def probe(self) -> Diagnostic | None:
        try:
            self._child_env()
        except CollectorError as exc:
            return exc.code
        return None

    def collect(self) -> list[dict]:
        try:
            raw = local_json(list(self.options["argv"]), self._child_env(), self.timeout)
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
