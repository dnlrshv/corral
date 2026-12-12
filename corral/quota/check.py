"""Local credential state report for ``corral quota check --json`` (APP-20..22, APP-32)."""

from __future__ import annotations

import os
import re
from datetime import datetime, timedelta
from typing import Any

from corral.quota.collectors import CollectorGroup, groups
from corral.quota.collectors.cached import CachedProvider
from corral.quota.collectors.claude_oauth_usage import ClaudeOAuthUsage
from corral.quota.collectors.transport import environment, local_status
from corral.quota.config import Pool, QuotaConfig
from corral.quota.schema import Diagnostic, timestamp
from corral.quota.store import QuotaStore
from corral.redaction import _CREDENTIAL_KEY, check_outbound_safe

_STATUS_TIMEOUT_S = 5.0
_EXPIRING_WINDOW = timedelta(hours=2)
_CREDENTIAL_KEY_RE = re.compile(rf"(?i)^(?:{_CREDENTIAL_KEY})$")

_KINDS = {
    "claude-oauth-usage": "claude-oauth",
    "codex-app-server": "codex-login",
    "antigravity-agy": "agy-login",
    "alibaba-token-plan": "bailian-login",
    "metered-balance": "api-key",
    "command": "command",
}


def _folder_env(
    pools: list[Pool], fallback_key: str | None, fallback_value: str | None
) -> dict[str, str]:
    env: dict[str, str] = {}
    for pool in pools:
        if pool.launch and pool.launch.env:
            for key, value in pool.launch.env.items():
                if (
                    key in env
                    or _CREDENTIAL_KEY_RE.fullmatch(key)
                    or check_outbound_safe(value)
                ):
                    continue
                if "/" in value or value.startswith("~"):
                    env[key] = os.path.expanduser(value)
    if fallback_key and fallback_key not in env and fallback_value:
        env[fallback_key] = fallback_value
    return env


def _login_command(
    collector_type: str, options: dict, pools: list[Pool]
) -> dict[str, Any] | None:
    if collector_type == "claude-oauth-usage":
        return {
            "argv": ["claude", "auth", "login"],
            "env": _folder_env(pools, "CLAUDE_CONFIG_DIR", options.get("config_dir")),
        }
    if collector_type == "codex-app-server":
        return {
            "argv": [options["binary"], "login"],
            "env": _folder_env(pools, "CODEX_HOME", options.get("config_dir")),
        }
    if collector_type == "antigravity-agy":
        return {
            "argv": [options["binary"], "login"],
            "env": _folder_env(pools, "HOME", options.get("home")),
        }
    if collector_type == "alibaba-token-plan":
        return {
            "argv": [options["binary"], "auth", "login"],
            "env": _folder_env(pools, "HOME", options.get("home")),
        }
    return None


def _last_poll(
    group: CollectorGroup,
    collector: Any,
    latest_rows: list[dict],
    store: QuotaStore | None,
) -> tuple[str | None, bool]:
    """Return ``(last_error, poll_failed)`` from the Store's latest poll for this source."""
    pool_ids = {pool.id for pool in group.pools}
    matching = [
        row
        for row in latest_rows
        if row["collector"] == group.name and row["pool"] in pool_ids
    ]
    latest_obs = max(
        matching,
        key=lambda row: (timestamp(row["observed_at"]), row["diagnostic"] is not None),
        default=None,
    )
    sample = (
        store.poll_sample(collector.source())
        if store is not None and isinstance(collector, CachedProvider)
        else None
    )
    if sample is not None and (
        latest_obs is None
        or timestamp(sample["observed_at"]) >= timestamp(latest_obs["observed_at"])
    ):
        last_error = sample.get("diagnostic")
        return last_error, last_error is not None
    if latest_obs is None:
        return None, False
    last_error = latest_obs.get("diagnostic")
    poll_failed = last_error is not None or latest_obs.get("confidence") != "live"
    return last_error, poll_failed


def _state_claude(
    collector: ClaudeOAuthUsage, now: datetime, last_error: str | None
) -> tuple[str, dict[str, Any]]:
    diag, meta = collector.credential_info()
    if diag in {
        Diagnostic.NO_CREDENTIAL,
        Diagnostic.UNAVAILABLE,
        Diagnostic.PARSE_ERROR,
    }:
        return "missing", meta
    if diag == Diagnostic.AUTH_EXPIRED or last_error == Diagnostic.AUTH_EXPIRED.value:
        return "expired", meta
    expires_at = meta["expires_at"]
    if expires_at is not None and timestamp(expires_at) <= now + _EXPIRING_WINDOW:
        return "expiring", meta
    return "ok", meta


def _state_other(
    collector_type: str, collector: Any, last_error: str | None, poll_failed: bool
) -> str:
    if collector.probe() is not None:
        return "missing"
    options = collector.options
    timeout = min(collector.timeout, _STATUS_TIMEOUT_S)
    if collector_type == "codex-app-server":
        status = local_status(
            [options["binary"], "login", "status"],
            environment(
                home=options["config_dir"], extra={"CODEX_HOME": options["config_dir"]}
            ),
            timeout,
        )
        return "ok" if status == 0 and not poll_failed else "unknown"
    if collector_type == "alibaba-token-plan":
        status = local_status(
            [options["binary"], "auth", "status"],
            environment(home=options["home"], extra={"DO_NOT_TRACK": "1"}),
            timeout,
        )
        if status is not None and status != 0:
            return "expired"
        return "ok" if status == 0 and not poll_failed else "unknown"
    if collector_type == "metered-balance":
        return "expired" if last_error == Diagnostic.AUTH_EXPIRED.value else "ok"
    return "unknown" if poll_failed else "ok"


def check_credentials(
    config: QuotaConfig, store: QuotaStore | None, now: datetime
) -> list[dict[str, Any]]:
    """Build the credential-free JSON status list for local collectors."""
    latest_rows = store.latest_per_collector_pool() if store is not None else []
    entries: list[dict[str, Any]] = []
    for group in groups(config):
        collector_type = group.pools[0].collector.type
        kind = _KINDS.get(collector_type)
        if kind is None:
            continue
        collector = group.build(config, store, now)
        last_error, poll_failed = _last_poll(group, collector, latest_rows, store)
        meta: dict[str, Any] = {
            "expires_at": None,
            "renewable": False,
            "account_hint": None,
        }
        if isinstance(collector, ClaudeOAuthUsage):
            state, meta = _state_claude(collector, now, last_error)
        else:
            state = _state_other(collector_type, collector, last_error, poll_failed)
        entry: dict[str, Any] = {
            "collector": group.name,
            "pools": [pool.id for pool in group.pools],
            "kind": kind,
            "state": state,
            "renewable": meta["renewable"],
            "expires_at": meta["expires_at"],
            "account_hint": meta["account_hint"],
            "last_error": last_error,
        }
        login = _login_command(collector_type, collector.options, group.pools)
        if login is not None:
            entry["login"] = login
        entries.append(entry)
    return entries
