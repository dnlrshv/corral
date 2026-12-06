"""Quota collector registry."""

from dataclasses import dataclass
from datetime import datetime

from corral.quota.collectors.alibaba_token_plan import AlibabaTokenPlan
from corral.quota.collectors.antigravity_agy import AntigravityAgy
from corral.quota.collectors.base import Collector, Provider
from corral.quota.collectors.claude_oauth_usage import ClaudeOAuthUsage
from corral.quota.collectors.codex_app_server import CodexAppServer
from corral.quota.collectors.command import Command
from corral.quota.collectors.metered_balance import MeteredBalance
from corral.quota.config import Pool, QuotaConfig
from corral.quota.schema import QuotaError
from corral.quota.store import QuotaStore


class Manual(Provider):
    def collect(self) -> list[dict]:
        return []  # The record CLI writes each manual reading explicitly.


_TYPES: dict[str, type[Provider]] = {
    "claude-oauth-usage": ClaudeOAuthUsage,
    "codex-app-server": CodexAppServer,
    "antigravity-agy": AntigravityAgy,
    "alibaba-token-plan": AlibabaTokenPlan,
    "metered-balance": MeteredBalance,
    "command": Command,
    "manual": Manual,
}


@dataclass
class CollectorGroup:
    name: str
    pools: list[Pool]

    def build(self, config: QuotaConfig, store: QuotaStore | None, now: datetime) -> Collector:
        return _TYPES[self.pools[0].collector.type](self.pools, config, store, now)


def groups(config: QuotaConfig, only: str | None = None) -> list[CollectorGroup]:
    names = {pool.collector.name for pool in config.pools.values()}
    if only is not None and only not in names and only.replace("_", "-") not in _TYPES:
        raise QuotaError("unknown quota collector selection")
    found = {}
    for pool in config.pools.values():
        collector = pool.collector
        if only is not None:
            matches = (collector.name == only if only in names
                       else collector.type == only.replace("_", "-"))
            if not matches:
                continue
        found.setdefault(collector.name, CollectorGroup(collector.name, [])).pools.append(pool)
    if only is not None and not found:
        raise QuotaError("no configured collector matches")
    return list(found.values())
