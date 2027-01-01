"""Load the opt-in quota registry without echoing YAML or credential locations."""

from __future__ import annotations

import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from corral.quota.endpoint import aggregator_url, bind_host, bind_port
from corral.quota.run_output import FORMATS
from corral.quota.schema import KINDS, MAX_ITEMS, SCHEMA_VERSION, WINDOW_MINUTES, QuotaError
from corral.quota.schema import fields, number, safe_alias
from corral.redaction import check_outbound_safe

MAX_CONFIG_BYTES = 256 * 1024
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z_0-9]*")
_COMMON_OPTIONS = {"name", "timeout_seconds", "windows"}
_OPTIONS = {
    "claude-oauth-usage": {"config_dir", "keychain_service", "poll_minutes"},
    "codex-app-server": {"binary", "config_dir", "sessions_dir"},
    "antigravity-agy": {"binary", "home"},
    "alibaba-token-plan": {"binary", "home"},
    "metered-balance": {"adapter", "auth_env", "keychain_service"},
    "command": {"argv", "auth_env", "keychain_service"},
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


MODES = ("separated", "pooled")
RULES_MODES = ("off", "personal", "all")
DEFAULT_STRIP_ENV = (
    "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "OPENAI_API_KEY", "CODEX_API_KEY",
    "GEMINI_API_KEY", "GOOGLE_API_KEY", "DASHSCOPE_API_KEY",
)
_PROMPT = "{prompt}"
_PROMPT_FILE = "{prompt_file}"
MODEL_PLACEHOLDER = "{model}"
_LAUNCH_LABELS = ("harness", "tier", "requested_model", "requested_effort")
REPOSITORY = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")


@dataclass(frozen=True)
class ReadOnlyLaunch:
    """``launch.read_only``: the command, environment and output format of a read-only job."""
    argv: tuple[str, ...]
    env: dict[str, str]
    pass_env: tuple[str, ...] = ()
    output_format: str | None = None


@dataclass(frozen=True)
class RefusalPattern:
    """One ``launch.refusal_patterns`` entry, optionally bound to a resetting constraint."""
    pattern: str
    constraint: str | None = None


@dataclass(frozen=True)
class LaunchConfig:
    """How to delegate one task to a pool (13.2). Trusted only from user configuration."""
    argv: tuple[str, ...]
    env: dict[str, str]
    refusal_patterns: tuple[RefusalPattern, ...]
    prompt_in_argv: bool = False
    pass_env: tuple[str, ...] = ()
    strip_env: tuple[str, ...] = DEFAULT_STRIP_ENV
    early_exit_seconds: float = 30.0
    cooldown_minutes: float = 15.0
    rules_in_argv: bool = False
    # Labels for attempt records. Harness and tier select rules, and requested_model is the default.
    harness: str | None = None
    tier: str | None = None
    requested_model: str | None = None
    requested_effort: str | None = None
    output_format: str | None = None
    read_only: ReadOnlyLaunch | None = None
    max_prompt_bytes: int | None = None
    # Set only on the launch derived for a ``--read-only`` job: the child gets a minimal environment.
    read_only_job: bool = False
    models: tuple[str, ...] = ()


@dataclass(frozen=True)
class RepositoryPolicy:
    allow: tuple[str, ...] = ()
    deny: tuple[str, ...] = ()

    def permits(self, repo: str | None) -> bool:
        from fnmatch import fnmatchcase

        if repo is None:
            return not (self.allow or self.deny)
        repo = repo.casefold()
        if any(fnmatchcase(repo, pattern.casefold()) for pattern in self.deny):
            return False
        return not self.allow or any(fnmatchcase(repo, pattern.casefold()) for pattern in self.allow)


@dataclass(frozen=True)
class Pool:
    id: str
    account: str
    kind: str
    constraints: tuple[str, ...]
    collector: CollectorConfig
    monthly_spend_target_usd: float | None = None
    prior_weight: float | None = None
    launch: LaunchConfig | None = None
    repositories: RepositoryPolicy = field(default_factory=RepositoryPolicy)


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
class DisplayConfig:
    order: tuple[str, ...] = ()
    labels: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class QuotaConfig:
    accounts: dict[str, tuple[str, ...]]
    pools: dict[str, Pool]
    constraints: dict[str, int | None]
    contexts: dict[str, str]
    default_context: str | None
    engine: Any = None
    role_preferences: Any = None
    aggregator: AggregatorConfig = field(default_factory=AggregatorConfig)
    mode: str = "separated"
    mode_by_repository: dict[str, str] = field(default_factory=dict)
    rules: str = "off"
    display: DisplayConfig = field(default_factory=DisplayConfig)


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

    if "keychain_service" in options:
        options["keychain_service"] = _text(options["keychain_service"])
        if options["keychain_service"].startswith("-"):
            raise QuotaError("invalid keychain service")
    if kind == "claude-oauth-usage":
        if len({"config_dir", "keychain_service"} & options.keys()) != 1:
            raise QuotaError("Claude requires exactly one credential source")
        options["poll_minutes"] = number(options.get("poll_minutes", 5))
        if not 5 <= options["poll_minutes"] <= 240:
            raise QuotaError("collector poll_minutes must be within [5, 240]")
    if kind == "codex-app-server" and "config_dir" not in options:
        raise QuotaError("Codex requires a config_dir")
    if kind in {"antigravity-agy", "alibaba-token-plan"} and "home" not in options:
        raise QuotaError("provider CLI requires an explicit home")
    if kind == "alibaba-token-plan" and "binary" not in options:
        raise QuotaError("Alibaba requires a configured binary")
    if kind == "metered-balance":
        if options.get("adapter") not in ("deepseek", "moonshot"):
            raise QuotaError("unknown metered balance adapter")
        if len({"auth_env", "keychain_service"} & options.keys()) != 1:
            raise QuotaError("metered balance requires exactly one of auth_env or keychain_service")
    if kind == "command" and len({"auth_env", "keychain_service"} & options.keys()) > 1:
        raise QuotaError("command cannot set both auth_env and keychain_service")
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


def _display(value: Any) -> DisplayConfig:
    if value is None:
        return DisplayConfig()
    raw = fields(value, set(), {"order", "labels"})
    order_raw = raw.get("order", [])
    if not isinstance(order_raw, list) or len(order_raw) > MAX_ITEMS:
        raise QuotaError("display.order must be a list of pool aliases")
    order = tuple("*" if item == "*" else safe_alias(item) for item in order_raw)
    if len(set(order)) != len(order):
        raise QuotaError("duplicate entry in display.order")
    labels = {}
    for key, label in _mapping(raw.get("labels", {})).items():
        if len(labels) >= MAX_ITEMS:
            raise QuotaError("too many display.labels entries")
        labels[safe_alias(key)] = _text(label).strip()
    return DisplayConfig(order, labels)


def _parse(raw: Any, root: Path) -> QuotaConfig:
    data = fields(raw, {"schema_version", "accounts", "pools"}, {
        "default_context", "contexts", "constraints", "engine", "role_preferences", "aggregator",
        "mode", "run", "display",
    })
    if type(data["schema_version"]) is not int or data["schema_version"] != SCHEMA_VERSION:
        raise QuotaError("unsupported quota config schema version")
    accounts = {
        safe_alias(key): _aliases(fields(row, {"home_contexts"})["home_contexts"])
        for key, row in _mapping(data["accounts"]).items()
    }
    contexts = fields(data.get("contexts", {}), set(), {"repositories", "mode_by_repository"})
    mode = data.get("mode", "separated")
    if mode not in MODES:
        raise QuotaError("mode must be separated or pooled")
    rules = fields(data.get("run", {}), set(), {"rules"}).get("rules", "off")
    if rules is False:  # YAML reads a bare ``off`` as false.
        rules = "off"
    if rules not in RULES_MODES:
        raise QuotaError("run.rules must be off, personal or all")
    mode_by_repository = {}
    for repo, value in _mapping(contexts.get("mode_by_repository", {})).items():
        repo = safe_alias(repo).casefold()
        if not REPOSITORY.fullmatch(repo) or value not in MODES or repo in mode_by_repository:
            raise QuotaError("mode_by_repository needs owner/name keys and separated|pooled values")
        mode_by_repository[repo] = value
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
    has_profile_pools = False
    for key, row in _mapping(data["pools"]).items():
        pool_id = safe_alias(key)
        entry = fields(
            row, {"account", "kind", "collector"},
            {"profile_pools", "constraints", "monthly_spend_target_usd", "prior_weight",
             "launch", "repositories"},
        )
        account = safe_alias(entry["account"])
        if account not in accounts:
            raise QuotaError("pool refers to an unknown account")
        kind = entry["kind"]
        if not isinstance(kind, str) or kind not in KINDS:
            raise QuotaError("unknown pool kind")
        has_profile_pools |= "profile_pools" in entry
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
        launch = _launch(entry["launch"], constraints, lengths) if "launch" in entry else None
        policy = _repository_policy(entry.get("repositories", {}))
        pools[pool_id] = Pool(pool_id, account, kind, constraints, collector, spend, prior,
                              launch, policy)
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
    config = QuotaConfig(
        accounts, pools, lengths, repositories, default_context,
        engine, preferences, _aggregator(data.get("aggregator", {}), pools),
        mode, mode_by_repository, rules, _display(data.get("display")),
    )
    if has_profile_pools:
        print("quota: warning: profile_pools is ignored and will be refused in a later release",
              file=sys.stderr)
    return config


def _env_names(value: Any, what: str) -> tuple[str, ...]:
    if not isinstance(value, list) or len(value) > MAX_ITEMS:
        raise QuotaError(f"{what} must be a list of environment variable names")
    names = tuple(_text(item) for item in value)
    if not all(_ENV_NAME.fullmatch(name) for name in names):
        raise QuotaError(f"invalid name in {what}")
    return names


def _output_format(raw: dict) -> str | None:
    output_format = raw.get("output_format")
    if "output_format" in raw and (not isinstance(output_format, str) or output_format not in FORMATS):
        raise QuotaError("invalid launch output_format")
    return output_format


def _argv(value: Any, prompt_in_argv: bool, *, model_in_argv: bool) -> tuple[str, ...]:
    if not isinstance(value, list) or not 0 < len(value) <= MAX_ITEMS:
        raise QuotaError("launch argv must be a non-empty list")
    argv = tuple(_text(item) for item in value)
    for placeholder in (_PROMPT, _PROMPT_FILE, MODEL_PLACEHOLDER):
        if argv[0] == placeholder:
            raise QuotaError(f"{placeholder} cannot be the executable")
        if any(placeholder in item and item != placeholder for item in argv):
            raise QuotaError(f"{placeholder} must be a whole argument")
    if _PROMPT in argv and not prompt_in_argv:
        raise QuotaError("{prompt} in argv requires prompt_in_argv: true")
    if argv.count(_PROMPT) + argv.count(_PROMPT_FILE) > 1:
        raise QuotaError("at most one prompt placeholder")
    if model_in_argv and argv.count(MODEL_PLACEHOLDER) != 1:
        raise QuotaError("launch.models requires exactly one {model} in each launch argv")
    if not model_in_argv and MODEL_PLACEHOLDER in argv:
        raise QuotaError("{model} in argv requires launch.models")
    return argv


def _env(value: Any) -> dict[str, str]:
    env = {}
    for key, item in _mapping(value).items():
        if not isinstance(key, str) or not _ENV_NAME.fullmatch(key):
            raise QuotaError("invalid launch env name")
        env[key] = _text(item)
    return env


def _refusal_patterns(value: Any, constraints: tuple[str, ...],
                      lengths: dict[str, int | None]) -> tuple[RefusalPattern, ...]:
    if not isinstance(value, list) or len(value) > MAX_ITEMS:
        raise QuotaError("refusal_patterns must be a list")
    import re as _re

    result = []
    for entry in value:
        if isinstance(entry, str):
            pattern, constraint = _text(entry), None
        elif isinstance(entry, dict):
            row = fields(entry, {"pattern", "constraint"})
            pattern = _text(row["pattern"])
            constraint = safe_alias(row["constraint"])
            if constraint not in constraints:
                raise QuotaError("refusal pattern constraint must be declared by the pool")
            if lengths.get(constraint) is None:
                raise QuotaError("refusal pattern constraint must have a known window_minutes")
        else:
            raise QuotaError("refusal_patterns entries must be strings or {pattern, constraint} mappings")
        try:
            _re.compile(pattern, _re.IGNORECASE)
        except _re.error:
            raise QuotaError("invalid refusal pattern") from None
        result.append(RefusalPattern(pattern, constraint))
    return tuple(result)


def _launch(value: Any, constraints: tuple[str, ...],
            lengths: dict[str, int | None]) -> LaunchConfig:
    raw = fields(value, {"argv"}, {"env", "refusal_patterns", "prompt_in_argv", "pass_env",
                                   "strip_env", "early_exit_seconds", "cooldown_minutes",
                                   "rules_in_argv", "output_format", "read_only", "max_prompt_bytes",
                                   "models", *_LAUNCH_LABELS})
    output_format = _output_format(raw)
    prompt_in_argv = raw.get("prompt_in_argv", False)
    if type(prompt_in_argv) is not bool:
        raise QuotaError("prompt_in_argv must be true or false")
    rules_in_argv = raw.get("rules_in_argv", False)
    if type(rules_in_argv) is not bool:
        raise QuotaError("rules_in_argv must be true or false")
    labels = {key: safe_alias(raw[key]) for key in _LAUNCH_LABELS if key in raw}
    models = ()
    if "models" in raw:
        models = _aliases(raw["models"])
        if not 1 <= len(models) <= 64:
            raise QuotaError("launch.models must contain 1 to 64 model aliases")
        if labels.get("requested_model") not in models:
            raise QuotaError("launch.requested_model must name a model in launch.models")
    argv = _argv(raw["argv"], prompt_in_argv, model_in_argv=bool(models))
    env = _env(raw.get("env", {}))
    patterns = _refusal_patterns(raw.get("refusal_patterns", []), constraints, lengths)
    early = number(raw.get("early_exit_seconds", 30))
    cooldown = number(raw.get("cooldown_minutes", 15))
    if not 0 < early <= 3600 or not 0 < cooldown <= 24 * 60:
        raise QuotaError("invalid launch timing")
    strip = DEFAULT_STRIP_ENV + _env_names(raw.get("strip_env", []), "strip_env")
    read_only = None
    if "read_only" in raw:
        block = fields(raw["read_only"], {"argv"}, {"env", "pass_env", "output_format"})
        read_only = ReadOnlyLaunch(_argv(block["argv"], prompt_in_argv, model_in_argv=bool(models)),
                                   _env(block.get("env", {})),
                                   _env_names(block.get("pass_env", []), "read_only.pass_env"),
                                   _output_format(block))
    max_prompt_bytes = raw.get("max_prompt_bytes")
    if max_prompt_bytes is not None and (type(max_prompt_bytes) is not int or max_prompt_bytes <= 0):
        raise QuotaError("max_prompt_bytes must be a positive whole number")
    return LaunchConfig(argv, env, patterns, prompt_in_argv,
                        _env_names(raw.get("pass_env", []), "pass_env"), strip, early, cooldown,
                        rules_in_argv, output_format=output_format, read_only=read_only,
                        max_prompt_bytes=max_prompt_bytes, models=models, **labels)


def _repository_policy(value: Any) -> RepositoryPolicy:
    raw = fields(value, set(), {"allow", "deny"})

    def patterns(key: str) -> tuple[str, ...]:
        items = raw.get(key, [])
        if not isinstance(items, list) or len(items) > MAX_ITEMS:
            raise QuotaError("repository patterns must be a list")
        result = tuple(_text(item) for item in items)
        if any(not REPOSITORY.fullmatch(item.replace("*", "x")) for item in result):
            raise QuotaError("repository patterns must look like owner/name")
        return result

    return RepositoryPolicy(patterns("allow"), patterns("deny"))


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


def user_config_path() -> Path:
    xdg = Path(os.environ.get("XDG_CONFIG_HOME", ""))
    root = xdg if xdg.is_absolute() else Path.home() / ".config"
    return root / "corral" / "corral.yaml"


def parse_quota_config(raw: bytes, root: Path) -> QuotaConfig:
    """Validate the contents of a quota file whose relative paths resolve in ``root``."""
    if len(raw) > MAX_CONFIG_BYTES:
        raise QuotaError("quota configuration exceeds the size limit")
    try:
        return _parse(yaml.load(raw, Loader=_UniqueLoader), root)
    except (yaml.YAMLError, RecursionError, UnicodeError):
        raise QuotaError("invalid quota YAML") from None


def load_quota_config(path: Path) -> QuotaConfig:
    try:
        with Path(path).open("rb") as handle:
            raw = handle.read(MAX_CONFIG_BYTES + 1)
    except OSError:
        raise QuotaError("could not read quota configuration") from None
    return parse_quota_config(raw, Path(path).resolve().parent)
