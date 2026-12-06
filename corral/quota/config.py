"""Load the opt-in quota registry without echoing YAML or credential locations."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from corral.quota.endpoint import aggregator_url, bind_host, bind_port
from corral.quota.schema import KINDS, MAX_ITEMS, SCHEMA_VERSION, WINDOW_MINUTES, QuotaError
from corral.quota.schema import fields, number, safe_alias
from corral.redaction import check_outbound_safe

MAX_CONFIG_BYTES = 256 * 1024
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z_0-9]*")
_COMMON_OPTIONS = {"name", "timeout_seconds", "windows"}
_OPTIONS = {
    "claude-oauth-usage": {"config_dir", "keychain_service"},
    "codex-app-server": {"binary", "config_dir", "sessions_dir"},
    "antigravity-agy": {"binary", "home"},
    "alibaba-token-plan": {"binary", "home"},
    "metered-balance": {"adapter", "auth_env"},
    "command": {"argv", "auth_env"},
    "manual": set(),
}
_WINDOW_TYPES = {"claude-oauth-usage", "codex-app-server", "antigravity-agy", "alibaba-token-plan"}


class _UniqueLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        result = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            try:
                if key in result:
                    raise QuotaError("duplicate quota YAML key")
                result[key] = self.construct_object(value_node, deep=deep)
            except TypeError:
                raise QuotaError("invalid quota YAML key") from None
        return result


@dataclass(frozen=True)
class CollectorConfig:
    name: str
    type: str
    options: dict
    windows: dict[str, str]
    timeout: float


@dataclass(frozen=True)
class Pool:
    id: str
    account: str
    kind: str
    profile_pools: tuple[str, ...]
    constraints: tuple[str, ...]
    collector: CollectorConfig
    monthly_spend_target_usd: float | None = None
    prior_weight: float | None = None


@dataclass(frozen=True)
class WriterConfig:
    token_env: str
    pools: frozenset[str]


@dataclass(frozen=True)
class AggregatorConfig:
    url: str | None = None
    bind: str = "127.0.0.1"
    port: int = 8787
    read_token_env: str | None = None
    writers: dict[str, WriterConfig] = field(default_factory=dict)
    push_token_env: str | None = None


@dataclass(frozen=True)
class QuotaConfig:
    accounts: dict[str, tuple[str, ...]]
    pools: dict[str, Pool]
    profile_pools: dict[str, str]
    constraints: dict[str, int | None]
    contexts: dict[str, str]
    default_context: str | None
    engine: Any = None
    role_preferences: Any = None
    aggregator: AggregatorConfig = field(default_factory=AggregatorConfig)


def _mapping(value: Any) -> dict:
    if not isinstance(value, dict):
        raise QuotaError("expected a quota config mapping")
    return value


def _aliases(value: Any) -> tuple[str, ...]:
    if not isinstance(value, list) or len(value) > MAX_ITEMS:
        raise QuotaError("expected a list of quota aliases")
    result = tuple(safe_alias(item) for item in value)
    if len(set(result)) != len(result):
        raise QuotaError("duplicate alias in quota config list")
    return result


def _text(value: Any) -> str:
    if (
        not isinstance(value, str) or not value.strip() or len(value) > 4096
        or any(ord(c) < 32 for c in value) or check_outbound_safe(value)
    ):
        raise QuotaError("invalid collector option value")
    return value


def _env_name(value: Any) -> str:
    if not isinstance(value, str) or len(value) > 255 or not _ENV_NAME.fullmatch(value):
        raise QuotaError("invalid credential environment variable name")
    return value


def _aggregator(value: Any, pools: dict[str, Pool]) -> AggregatorConfig:
    raw = fields(value, set(), {"url", "bind", "port", "read_token_env", "writers", "push_token_env"})
    read_env = _env_name(raw["read_token_env"]) if "read_token_env" in raw else None
    push_env = _env_name(raw["push_token_env"]) if "push_token_env" in raw else None
    server_envs = {read_env}
    writers = {}
    entries = _mapping(raw.get("writers", {}))
    if len(entries) > MAX_ITEMS:
        raise QuotaError("too many aggregator writers")
    for key, entry in entries.items():
        name = safe_alias(key)
        row = fields(entry, {"token_env", "pools"})
        env = _env_name(row["token_env"])
        if env in server_envs:
            raise QuotaError("aggregator read and writer token variables must be distinct")
        server_envs.add(env)
        scope = frozenset(_aliases(row["pools"]))
        if not scope or not scope <= pools.keys():
            raise QuotaError("aggregator writer requires configured pools")
        writers[name] = WriterConfig(env, scope)
    return AggregatorConfig(
        url=aggregator_url(raw["url"]) if "url" in raw else None,
        bind=bind_host(raw.get("bind", "127.0.0.1")), port=bind_port(raw.get("port", 8787)),
        read_token_env=read_env, writers=writers, push_token_env=push_env,
    )


def _path(value: Any, root: Path) -> str:
    try:
        return str((root / Path(_text(value)).expanduser()).resolve())
    except (OSError, RuntimeError):
        raise QuotaError("invalid collector path") from None


def _binary(value: Any, root: Path) -> str:
    binary = _text(value)
    return _path(binary, root) if "/" in binary or binary.startswith("~") else binary


def _collector(value: Any, pool: str, constraints: tuple[str, ...], root: Path) -> CollectorConfig:
    raw = fields(value, {"type"}, set().union(_COMMON_OPTIONS, *_OPTIONS.values()))
    if not isinstance(raw["type"], str):
        raise QuotaError("unknown quota collector type")
    kind = raw["type"].replace("_", "-")
    if kind not in _OPTIONS:
        raise QuotaError("unknown quota collector type")
    common = _COMMON_OPTIONS if kind in _WINDOW_TYPES else _COMMON_OPTIONS - {"windows"}
    fields(raw, {"type"}, common | _OPTIONS[kind])
    options = {key: value for key, value in raw.items() if key in _OPTIONS[kind]}
    name = safe_alias(raw.get("name", pool))
    timeout = number(raw.get("timeout_seconds", 60 if kind == "antigravity-agy" else 20))
    if not 0 < timeout <= 120:
        raise QuotaError("collector timeout_seconds must be within (0, 120]")
    windows = {safe_alias(k): safe_alias(v) for k, v in _mapping(raw.get("windows", {})).items()}
    if not set(windows.values()) <= set(constraints):
        raise QuotaError("collector windows must map to constraints declared by the pool")

    if kind == "claude-oauth-usage":
        if len({"config_dir", "keychain_service"} & options.keys()) != 1:
            raise QuotaError("Claude requires exactly one credential source")
        if "keychain_service" in options:
            options["keychain_service"] = _text(options["keychain_service"])
            if options["keychain_service"].startswith("-"):
                raise QuotaError("invalid keychain service")
    if kind == "codex-app-server" and "config_dir" not in options:
        raise QuotaError("Codex requires a config_dir")
    if kind in {"antigravity-agy", "alibaba-token-plan"} and "home" not in options:
        raise QuotaError("provider CLI requires an explicit home")
    if kind == "alibaba-token-plan" and "binary" not in options:
        raise QuotaError("Alibaba requires a configured binary")
    if kind == "metered-balance":
        if options.get("adapter") not in ("deepseek", "moonshot"):
            raise QuotaError("unknown metered balance adapter")
        if "auth_env" not in options:
            raise QuotaError("metered balance requires auth_env")
    if "auth_env" in options and not _ENV_NAME.fullmatch(_text(options["auth_env"])):
        raise QuotaError("invalid credential environment variable name")
    if kind == "command":
        argv = options.get("argv")
        if not isinstance(argv, list) or not 0 < len(argv) <= MAX_ITEMS:
            raise QuotaError("command collector requires an argv list")
        options["argv"] = (_binary(argv[0], root), *(_text(arg) for arg in argv[1:]))
    if kind in {"codex-app-server", "antigravity-agy", "alibaba-token-plan"}:
        default = {"codex-app-server": "codex", "antigravity-agy": "agy", "alibaba-token-plan": "bl"}
        options["binary"] = _binary(options.get("binary", default[kind]), root)
    for key in {"config_dir", "sessions_dir", "home"} & options.keys():
        options[key] = _path(options[key], root)
    return CollectorConfig(name, kind, options, windows, timeout)


def _parse(raw: Any, root: Path) -> QuotaConfig:
    data = fields(raw, {"schema_version", "accounts", "pools"}, {
        "default_context", "contexts", "constraints", "engine", "role_preferences", "aggregator",
    })
    if type(data["schema_version"]) is not int or data["schema_version"] != SCHEMA_VERSION:
        raise QuotaError("unsupported quota config schema version")
    accounts = {
        safe_alias(key): _aliases(fields(row, {"home_contexts"})["home_contexts"])
        for key, row in _mapping(data["accounts"]).items()
    }
    contexts = fields(data.get("contexts", {}), set(), {"repositories"})
    repositories = {
        safe_alias(key): safe_alias(context)
        for key, context in _mapping(contexts.get("repositories", {})).items()
    }
    if any(len(repo.split("/")) != 2 or repo.endswith("/") for repo in repositories):
        raise QuotaError("repository context keys must be owner/name")
    default_context = safe_alias(data["default_context"]) if "default_context" in data else None
    lengths: dict[str, int | None] = {}
    for key, definition in _mapping(data.get("constraints", {})).items():
        constraint_id = safe_alias(key)
        length = fields(definition, {"window_minutes"})["window_minutes"]
        if type(length) is not int or not 0 < length <= 2**31 - 1:
            raise QuotaError("invalid configured window_minutes")
        lengths[constraint_id] = length
    pools = {}
    profile_pools: dict[str, str] = {}
    for key, row in _mapping(data["pools"]).items():
        pool_id = safe_alias(key)
        entry = fields(
            row, {"account", "kind", "collector"},
            {"profile_pools", "constraints", "monthly_spend_target_usd", "prior_weight"},
        )
        account = safe_alias(entry["account"])
        if account not in accounts:
            raise QuotaError("pool refers to an unknown account")
        kind = entry["kind"]
        if not isinstance(kind, str) or kind not in KINDS:
            raise QuotaError("unknown pool kind")
        profiles = _aliases(entry.get("profile_pools", []))
        constraints = _aliases(entry.get("constraints", []))
        for constraint_id in constraints:
            lengths.setdefault(constraint_id, WINDOW_MINUTES.get(constraint_id.rsplit(":", 1)[-1]))
        collector = _collector(entry["collector"], pool_id, constraints, root)
        if collector.type == "metered-balance" and kind != "metered":
            raise QuotaError("metered-balance requires a metered pool")
        spend = None
        if "monthly_spend_target_usd" in entry:
            spend = number(entry["monthly_spend_target_usd"])
            if kind != "metered" or spend < 0:
                raise QuotaError("invalid monthly spend target")
        prior = None
        if "prior_weight" in entry:
            prior = number(entry["prior_weight"])
            if prior <= 0:
                raise QuotaError("invalid prior_weight")
        for profile in profiles:
            if profile in profile_pools:
                raise QuotaError("profile pool maps to more than one quota pool")
            profile_pools[profile] = pool_id
        pools[pool_id] = Pool(pool_id, account, kind, profiles, constraints, collector, spend, prior)
    names: dict[str, tuple] = {}
    for pool in pools.values():
        collector = pool.collector
        identity = collector.type, collector.options, collector.timeout
        if names.setdefault(collector.name, identity) != identity:
            raise QuotaError("collector name refers to different sources")
    preferences = _preferences(data.get("role_preferences"), pools)
    engine = data.get("engine")
    if engine is not None and not isinstance(engine, dict):
        raise QuotaError("engine must be a mapping")
    return QuotaConfig(
        accounts, pools, profile_pools, lengths, repositories, default_context,
        engine, preferences, _aggregator(data.get("aggregator", {}), pools),
    )


def _preferences(value: Any, pools: dict) -> dict | None:
    """role -> {pool: multiplier >= 0}. A multiplier of 0 makes the pool ineligible."""
    if value is None:
        return None
    result = {}
    for role, table in _mapping(value).items():
        entries = {}
        for pool, weight in _mapping(table).items():
            pool = safe_alias(pool)
            if pool not in pools:
                raise QuotaError("role preference refers to an unknown pool")
            weight = number(weight)
            if weight < 0:
                raise QuotaError("role preference must be non-negative")
            entries[pool] = weight
        result[safe_alias(role)] = entries
    return result


def load_quota_config(path: Path) -> QuotaConfig:
    try:
        with Path(path).open("rb") as handle:
            raw = handle.read(MAX_CONFIG_BYTES + 1)
    except OSError:
        raise QuotaError("could not read quota configuration") from None
    if len(raw) > MAX_CONFIG_BYTES:
        raise QuotaError("quota configuration exceeds the size limit")
    try:
        return _parse(yaml.load(raw, Loader=_UniqueLoader), Path(path).resolve().parent)
    except (yaml.YAMLError, RecursionError, UnicodeError):
        raise QuotaError("invalid quota YAML") from None
