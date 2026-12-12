"""Spec-derived tests for corral phase 1 of docs/quota-app.md (APP-20..22, APP-30..32, APP-52)."""

from __future__ import annotations

import io
import json
from datetime import datetime, timedelta
from http.client import HTTPConnection
from threading import Thread
from urllib.error import HTTPError

import pytest

from corral.cli import main
from corral.execution.store import Store
from corral.quota import cli
from corral.quota.collectors import groups, transport
from corral.quota.config import load_quota_config
from corral.quota.schema import UTC, QuotaError, iso
from corral.quota.server import create_server
from corral.quota.store import QuotaStore
from corral.quota.wire import PREFIX

NOW = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
RESET = "2026-12-12T17:00:00Z"
FIXTURE_KEY = "-".join(("fixture", "api", "key", "value"))
FIXTURE_ACCESS = "-".join(("fixture", "oauth", "access", "value"))
FIXTURE_REFRESH = "-".join(("fixture", "oauth", "refresh", "value"))


@pytest.fixture(autouse=True)
def deny_real_io(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("test attempted unfaked provider or network I/O")

    monkeypatch.setattr(transport, "build_opener", forbidden)
    monkeypatch.setattr(transport.subprocess, "Popen", forbidden)
    monkeypatch.setattr(transport.shutil, "which", lambda *_a, **_k: "/tmp/fixture-bin")


def _fake_http(monkeypatch, replies):
    calls = []
    monkeypatch.setattr(transport, "_tls_context", lambda: None)
    queue = list(replies) if isinstance(replies, list) else [replies]

    class Opener:
        def open(self, request, *, timeout):
            calls.append((request, timeout))
            reply = queue.pop(0) if len(queue) > 1 else queue[0]
            if isinstance(reply, BaseException):
                raise reply
            return io.BytesIO(
                reply if isinstance(reply, bytes) else json.dumps(reply).encode()
            )

    monkeypatch.setattr(transport, "build_opener", lambda *_h: Opener())
    return calls


def _fake_popen(monkeypatch, handler):
    calls = []

    class Process:
        def __init__(self, stdout_bytes: bytes, code: int):
            self.stdout = io.BytesIO(stdout_bytes)
            self._code = code
            self.finished = False

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            pass

        def wait(self, *, timeout=None):
            self.finished = True
            return self._code

        def kill(self):
            self.finished = True

        def poll(self):
            return self._code if self.finished else None

    def popen(argv, **kw):
        calls.append((argv, kw))
        stdout_bytes, code = handler(argv, kw)
        return Process(stdout_bytes, code)

    def read(stdout, _deadline):
        return stdout.read(8192)

    monkeypatch.setattr(transport.subprocess, "Popen", popen)
    monkeypatch.setattr(transport, "read_chunk", read)
    return calls


@pytest.fixture
def project(tmp_path, monkeypatch):
    state_dir = tmp_path / "state"
    monkeypatch.setenv("XDG_STATE_HOME", str(state_dir))
    monkeypatch.setattr(cli, "utc_now", lambda: NOW)
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "corral.yaml").write_text("quota_file: quota.yaml\n")
    monkeypatch.chdir(repo)

    def write(pools, *, extra=None):
        doc = {
            "schema_version": 1,
            "accounts": {"acct-a": {"home_contexts": ["ctx-1"]}},
            "pools": pools,
            **(extra or {}),
        }
        (repo / "quota.yaml").write_text(json.dumps(doc))
        return repo / "quota.yaml"

    return repo, state_dir / "corral" / "controller.sqlite", write


def _pool(
    collector,
    *,
    kind="subscription",
    constraints=("acct-a:5h", "acct-a:weekly"),
    launch=None,
):
    data = {
        "account": "acct-a",
        "kind": kind,
        "constraints": list(constraints) if kind != "metered" else [],
        "collector": collector,
    }
    if launch is not None:
        data["launch"] = launch
    return data


def _write_claude_creds(
    directory,
    *,
    access=FIXTURE_ACCESS,
    refresh=FIXTURE_REFRESH,
    expires_at=None,
    sub_type="max",
    extra=None,
):
    payload = {
        "claudeAiOauth": {
            "accessToken": access,
            "scopes": ["user:profile"],
            **({"refreshToken": refresh} if refresh is not None else {}),
            **(
                {"expiresAt": int(expires_at.timestamp() * 1000)}
                if expires_at is not None
                else {}
            ),
            **({"subscriptionType": sub_type} if sub_type is not None else {}),
            **(extra or {}),
        }
    }
    (directory / ".credentials.json").write_text(json.dumps(payload))


def test_app20_check_json_fields_kinds_and_skips_manual(
    project, tmp_path, monkeypatch, capsys
):
    """APP-20: check --json prints one entry per local collector with exact fields and skips manual."""
    _, db, write = project
    claude_dir = tmp_path / "claude"
    codex_dir = tmp_path / "codex"
    agy_dir = tmp_path / "agy"
    bl_dir = tmp_path / "bl"
    for d in (claude_dir, codex_dir, agy_dir, bl_dir):
        d.mkdir()
    _write_claude_creds(
        claude_dir, expires_at=NOW + timedelta(hours=5), sub_type="team"
    )
    monkeypatch.setenv("TEST_API_KEY", FIXTURE_KEY)
    _fake_popen(monkeypatch, lambda argv, _kw: (b"", 0))

    write(
        {
            "p-claude": _pool(
                {"type": "claude-oauth-usage", "config_dir": str(claude_dir)}
            ),
            "p-codex": _pool(
                {"type": "codex-app-server", "config_dir": str(codex_dir)}
            ),
            "p-agy": _pool({"type": "antigravity-agy", "home": str(agy_dir)}),
            "p-bl": _pool(
                {"type": "alibaba-token-plan", "binary": "bl", "home": str(bl_dir)}
            ),
            "p-api": _pool(
                {
                    "type": "metered-balance",
                    "adapter": "deepseek",
                    "auth_env": "TEST_API_KEY",
                },
                kind="metered",
            ),
            "p-cmd": _pool({"type": "command", "argv": ["custom-probe"]}),
            "p-manual": _pool({"type": "manual"}),
        }
    )

    # Existing human-readable `check` output is unchanged.
    assert main(["quota", "check"]) == 0
    human_lines = capsys.readouterr().out.splitlines()
    assert human_lines == [
        "p-claude ok",
        "p-codex ok",
        "p-agy ok",
        "p-bl ok",
        "p-api ok",
        "p-cmd ok",
        "p-manual ok",
    ]
    assert not db.exists()

    assert main(["quota", "check", "--json"]) == 0
    assert not db.exists()
    entries = json.loads(capsys.readouterr().out)
    assert [e["collector"] for e in entries] == [
        "p-claude",
        "p-codex",
        "p-agy",
        "p-bl",
        "p-api",
        "p-cmd",
    ]
    by_kind = {e["kind"]: e for e in entries}
    assert set(by_kind) == {
        "claude-oauth",
        "codex-login",
        "agy-login",
        "bailian-login",
        "api-key",
        "command",
    }
    expected_keys = {
        "collector",
        "pools",
        "kind",
        "state",
        "renewable",
        "expires_at",
        "account_hint",
        "last_error",
    }
    for kind in ("api-key", "command"):
        assert set(by_kind[kind]) == expected_keys
        assert "login" not in by_kind[kind]
    for kind in ("claude-oauth", "codex-login", "agy-login", "bailian-login"):
        assert set(by_kind[kind]) == expected_keys | {"login"}
        assert set(by_kind[kind]["login"]) == {"argv", "env"}


def test_app20_and_app52_no_secrets_in_check_json_or_display(
    project, tmp_path, monkeypatch, capsys
):
    """APP-20, APP-52: check --json and /v1/quota/display never leak tokens, keys, emails or account ids."""
    repo, db, write = project
    claude_dir = tmp_path / "claude"
    claude_dir.mkdir()
    secret_email = "alice@example.org"
    secret_acct = "acct-id-998877665544"
    secret_org = "org-1234567890abcdef123456"
    secret_keychain = "-".join(("keychain", "api", "secret", "999"))
    secret_env = "-".join(("env", "api", "secret", "888"))
    read_token = "-".join(("read", "bearer", "secret", "777"))

    _write_claude_creds(
        claude_dir,
        access=FIXTURE_ACCESS,
        refresh=FIXTURE_REFRESH,
        expires_at=NOW + timedelta(hours=5),
        sub_type=secret_email,  # deliberately put an email in subscriptionType
        extra={
            "email": secret_email,
            "accountId": secret_acct,
            "organizationUuid": secret_org,
        },
    )
    monkeypatch.setenv("TEST_READ_TOK", read_token)
    monkeypatch.setenv("TEST_METERED_ENV", secret_env)
    _fake_popen(monkeypatch, lambda argv, _kw: (secret_keychain.encode(), 0))

    cfg_path = write(
        {
            "p-claude": _pool(
                {"type": "claude-oauth-usage", "config_dir": str(claude_dir)},
                launch={
                    "argv": ["claude", "-p"],
                    "env": {
                        "CLAUDE_CONFIG_DIR": str(claude_dir),
                        "ANTHROPIC_API_KEY": str(claude_dir),
                        "PLAIN_FLAG": "not-a-path",
                    },
                },
            ),
            "p-api": _pool(
                {
                    "type": "metered-balance",
                    "adapter": "deepseek",
                    "auth_env": "TEST_METERED_ENV",
                },
                kind="metered",
            ),
            "p-kc": _pool(
                {
                    "type": "command",
                    "argv": ["probe"],
                    "keychain_service": "corral:p-kc",
                }
            ),
        },
        extra={"aggregator": {"port": 0, "read_token_env": "TEST_READ_TOK"}},
    )

    assert main(["quota", "check", "--json"]) == 0
    check_raw = capsys.readouterr().out
    entries = json.loads(check_raw)
    claude_entry = next(e for e in entries if e["collector"] == "p-claude")
    assert claude_entry["account_hint"] is None
    assert list(claude_entry["login"]["env"]) == ["CLAUDE_CONFIG_DIR"]

    store = QuotaStore(Store(db))
    store.append_observation(
        {
            "schema_version": 1,
            "observed_at": iso(NOW),
            "collector": "p-claude",
            "pool": "p-claude",
            "kind": "subscription",
            "confidence": "live",
            "diagnostic": None,
            "constraints": [
                {
                    "id": "acct-a:5h",
                    "pct_used": 10,
                    "resets_at": RESET,
                    "window_minutes": 300,
                }
            ],
            "balance": None,
        }
    )
    config = load_quota_config(cfg_path)
    with create_server(config, store, now=lambda: NOW) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            conn = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
            conn.request(
                "GET",
                PREFIX + "/display",
                headers={"Authorization": f"Bearer {read_token}"},
            )
            display_raw = conn.getresponse().read().decode()
            conn.close()
        finally:
            server.shutdown()
            thread.join(timeout=5)

    forbidden = (
        FIXTURE_ACCESS,
        FIXTURE_REFRESH,
        secret_email,
        secret_acct,
        secret_org,
        secret_keychain,
        secret_env,
        read_token,
        "ANTHROPIC_API_KEY",
        "not-a-path",
    )
    for text in (check_raw, display_raw):
        for secret in forbidden:
            assert secret not in text


def test_app21_claude_oauth_states_and_renewable(
    project, tmp_path, monkeypatch, capsys
):
    """APP-21: claude-oauth reports ok, expiring (<=2h), expired (past or 401/403), missing, and renewable."""
    _, db, write = project
    claude_dir = tmp_path / "claude"
    claude_dir.mkdir()
    write(
        {
            "p-claude": _pool(
                {"type": "claude-oauth-usage", "config_dir": str(claude_dir)}
            )
        }
    )

    # missing when .credentials.json absent
    assert main(["quota", "check", "--json"]) == 0
    (entry,) = json.loads(capsys.readouterr().out)
    assert (
        entry["state"] == "missing"
        and entry["renewable"] is False
        and entry["expires_at"] is None
    )

    # ok (>2h) with refreshToken
    _write_claude_creds(
        claude_dir,
        expires_at=NOW + timedelta(hours=3),
        refresh=FIXTURE_REFRESH,
        sub_type="max",
    )
    assert main(["quota", "check", "--json"]) == 0
    (entry,) = json.loads(capsys.readouterr().out)
    assert (
        entry["state"] == "ok"
        and entry["renewable"] is True
        and entry["account_hint"] == "max"
    )

    # expiring (<=2h) without refreshToken
    _write_claude_creds(
        claude_dir, expires_at=NOW + timedelta(hours=2), refresh=None, sub_type="pro"
    )
    assert main(["quota", "check", "--json"]) == 0
    (entry,) = json.loads(capsys.readouterr().out)
    assert (
        entry["state"] == "expiring"
        and entry["renewable"] is False
        and entry["account_hint"] == "pro"
    )

    # expired (past expiresAt) with refreshToken
    _write_claude_creds(
        claude_dir, expires_at=NOW - timedelta(minutes=1), refresh=FIXTURE_REFRESH
    )
    assert main(["quota", "check", "--json"]) == 0
    (entry,) = json.loads(capsys.readouterr().out)
    assert entry["state"] == "expired" and entry["renewable"] is True

    # non-auth error (rate_limited) keeps credential state ok while reporting last_error
    _write_claude_creds(
        claude_dir, expires_at=NOW + timedelta(hours=4), refresh=FIXTURE_REFRESH
    )
    store = QuotaStore(Store(db))
    store.append_observation(
        {
            "schema_version": 1,
            "observed_at": iso(NOW - timedelta(minutes=2)),
            "collector": "p-claude",
            "pool": "p-claude",
            "kind": "subscription",
            "confidence": "unknown",
            "diagnostic": "rate_limited",
            "constraints": [],
            "balance": None,
        }
    )
    assert main(["quota", "check", "--json"]) == 0
    (entry,) = json.loads(capsys.readouterr().out)
    assert entry["state"] == "ok" and entry["last_error"] == "rate_limited"

    # last poll auth_expired (401/403) forces expired even if expiresAt is future
    store.append_observation(
        {
            "schema_version": 1,
            "observed_at": iso(NOW - timedelta(minutes=1)),
            "collector": "p-claude",
            "pool": "p-claude",
            "kind": "subscription",
            "confidence": "unknown",
            "diagnostic": "auth_expired",
            "constraints": [],
            "balance": None,
        }
    )
    assert main(["quota", "check", "--json"]) == 0
    (entry,) = json.loads(capsys.readouterr().out)
    assert entry["state"] == "expired" and entry["last_error"] == "auth_expired"


def test_app21_other_kinds_states(project, tmp_path, monkeypatch, capsys):
    """APP-21: codex-login, agy-login, bailian-login, api-key, and command map states accurately."""
    _, db, write = project
    codex_dir = tmp_path / "codex"
    agy_dir = tmp_path / "agy"
    bl_dir = tmp_path / "bl"
    codex_dir.mkdir()
    agy_dir.mkdir()
    bl_dir.mkdir()

    write(
        {
            "p-codex": _pool(
                {"type": "codex-app-server", "config_dir": str(codex_dir)}
            ),
            "p-agy": _pool({"type": "antigravity-agy", "home": str(agy_dir)}),
            "p-bl": _pool(
                {"type": "alibaba-token-plan", "binary": "bl", "home": str(bl_dir)}
            ),
            "p-api": _pool(
                {
                    "type": "metered-balance",
                    "adapter": "moonshot",
                    "auth_env": "TEST_API",
                },
                kind="metered",
            ),
            "p-cmd": _pool({"type": "command", "argv": ["probe"]}),
        }
    )

    # Seed fallback / error observations
    store = QuotaStore(Store(db))
    store.append_observation(
        {
            "schema_version": 1,
            "observed_at": iso(NOW - timedelta(minutes=10)),
            "collector": "p-codex",
            "pool": "p-codex",
            "kind": "subscription",
            "confidence": "cached",
            "diagnostic": "unavailable",
            "constraints": [
                {
                    "id": "acct-a:5h",
                    "pct_used": 10,
                    "resets_at": RESET,
                    "window_minutes": 300,
                }
            ],
            "balance": None,
        }
    )
    store.append_observation(
        {
            "schema_version": 1,
            "observed_at": iso(NOW - timedelta(minutes=10)),
            "collector": "p-agy",
            "pool": "p-agy",
            "kind": "subscription",
            "confidence": "unknown",
            "diagnostic": "parse_error",
            "constraints": [],
            "balance": None,
        }
    )
    store.append_observation(
        {
            "schema_version": 1,
            "observed_at": iso(NOW - timedelta(minutes=10)),
            "collector": "p-api",
            "pool": "p-api",
            "kind": "metered",
            "confidence": "unknown",
            "diagnostic": "auth_expired",
            "constraints": [],
            "balance": None,
        }
    )
    store.append_observation(
        {
            "schema_version": 1,
            "observed_at": iso(NOW - timedelta(minutes=10)),
            "collector": "p-cmd",
            "pool": "p-cmd",
            "kind": "subscription",
            "confidence": "unknown",
            "diagnostic": "timeout",
            "constraints": [],
            "balance": None,
        }
    )

    # Bailian auth status returns 1 -> expired; API key present -> 401 last_error makes it expired
    monkeypatch.setenv("TEST_API", FIXTURE_KEY)
    _fake_popen(
        monkeypatch, lambda argv, _kw: (b"", 1 if argv[:2] == ["bl", "auth"] else 0)
    )

    assert main(["quota", "check", "--json"]) == 0
    by_name = {e["collector"]: e for e in json.loads(capsys.readouterr().out)}
    assert (by_name["p-codex"]["state"], by_name["p-codex"]["last_error"]) == (
        "unknown",
        "unavailable",
    )
    assert (by_name["p-agy"]["state"], by_name["p-agy"]["last_error"]) == (
        "unknown",
        "parse_error",
    )
    assert by_name["p-bl"]["state"] == "expired"
    assert (by_name["p-api"]["state"], by_name["p-api"]["last_error"]) == (
        "expired",
        "auth_expired",
    )
    assert (by_name["p-cmd"]["state"], by_name["p-cmd"]["last_error"]) == (
        "unknown",
        "timeout",
    )

    # Missing binary/env/folder reports missing
    monkeypatch.delenv("TEST_API")
    monkeypatch.setattr(transport.shutil, "which", lambda *_a, **_k: None)
    assert main(["quota", "check", "--json"]) == 0
    by_name = {e["collector"]: e for e in json.loads(capsys.readouterr().out)}
    assert all(e["state"] == "missing" for e in by_name.values())


def test_app22_login_argv_and_env_from_launch_or_collector(
    project, tmp_path, monkeypatch, capsys
):
    """APP-22: check --json builds login argv and env from launch.env falling back to config_dir/home."""
    _, _, write = project
    claude_dir = tmp_path / "claude"
    codex_dir = tmp_path / "codex"
    agy_dir = tmp_path / "agy"
    bl_dir = tmp_path / "bl"
    launch_dir = tmp_path / "launch-claude"
    for d in (claude_dir, codex_dir, agy_dir, bl_dir, launch_dir):
        d.mkdir()
    _fake_popen(monkeypatch, lambda *_a: (b"", 0))

    write(
        {
            "p-claude-launch": _pool(
                {"type": "claude-oauth-usage", "config_dir": str(claude_dir)},
                launch={
                    "argv": ["claude", "-p"],
                    "env": {"CLAUDE_CONFIG_DIR": str(launch_dir)},
                },
            ),
            "p-claude-keychain": _pool(
                {"type": "claude-oauth-usage", "keychain_service": "corral:claude-kc"}
            ),
            "p-codex": _pool(
                {
                    "type": "codex-app-server",
                    "binary": "/opt/bin/codex",
                    "config_dir": str(codex_dir),
                }
            ),
            "p-agy": _pool(
                {
                    "type": "antigravity-agy",
                    "binary": "/opt/bin/agy",
                    "home": str(agy_dir),
                }
            ),
            "p-bl": _pool(
                {
                    "type": "alibaba-token-plan",
                    "binary": "/opt/bin/bl",
                    "home": str(bl_dir),
                }
            ),
        }
    )
    assert main(["quota", "check", "--json"]) == 0
    by_name = {e["collector"]: e for e in json.loads(capsys.readouterr().out)}
    assert by_name["p-claude-launch"]["login"] == {
        "argv": ["claude", "auth", "login"],
        "env": {"CLAUDE_CONFIG_DIR": str(launch_dir)},
    }
    assert by_name["p-claude-keychain"]["login"] == {
        "argv": ["claude", "auth", "login"],
        "env": {},
    }
    assert by_name["p-codex"]["login"] == {
        "argv": ["/opt/bin/codex", "login"],
        "env": {"CODEX_HOME": str(codex_dir)},
    }
    assert by_name["p-agy"]["login"] == {
        "argv": ["/opt/bin/agy", "login"],
        "env": {"HOME": str(agy_dir)},
    }
    assert by_name["p-bl"]["login"] == {
        "argv": ["/opt/bin/bl", "auth", "login"],
        "env": {"HOME": str(bl_dir)},
    }


def test_app30_keychain_service_for_metered_and_command(project, tmp_path, monkeypatch):
    """APP-30: metered-balance and command accept keychain_service instead of auth_env and update cache key."""
    _, db, write = project
    # Mutual exclusion and missing validation
    for bad in (
        {
            "type": "metered-balance",
            "adapter": "deepseek",
            "auth_env": "A",
            "keychain_service": "svc",
        },
        {"type": "metered-balance", "adapter": "deepseek"},
        {
            "type": "command",
            "argv": ["probe"],
            "auth_env": "A",
            "keychain_service": "svc",
        },
        {"type": "metered-balance", "adapter": "deepseek", "keychain_service": "-bad"},
    ):
        cfg = write(
            {
                "p": _pool(
                    bad,
                    kind="metered"
                    if bad["type"] == "metered-balance"
                    else "subscription",
                )
            }
        )
        with pytest.raises(QuotaError):
            load_quota_config(cfg)

    store = QuotaStore(Store(db))
    calls_http = _fake_http(
        monkeypatch, {"balance_infos": [{"currency": "USD", "total_balance": "15.00"}]}
    )
    cmd_row = {
        "schema_version": 1,
        "observed_at": iso(NOW),
        "collector": "p-cmd",
        "pool": "p-cmd",
        "kind": "subscription",
        "confidence": "live",
        "diagnostic": None,
        "balance": None,
        "constraints": [
            {
                "id": "acct-a:5h",
                "pct_used": 10,
                "resets_at": RESET,
                "window_minutes": 300,
            }
        ],
    }

    def popen_handler(argv, _kw):
        if argv[0] == "/usr/bin/security":
            return (FIXTURE_KEY + "\n").encode(), 0
        return json.dumps([cmd_row]).encode(), 0

    calls_proc = _fake_popen(monkeypatch, popen_handler)
    cfg = load_quota_config(
        write(
            {
                "p-metered": _pool(
                    {
                        "type": "metered-balance",
                        "adapter": "deepseek",
                        "keychain_service": "corral:p-m",
                    },
                    kind="metered",
                ),
                "p-cmd": _pool(
                    {
                        "type": "command",
                        "argv": ["custom-probe"],
                        "keychain_service": "corral:p-c",
                    }
                ),
            }
        )
    )
    grps = {g.name: g.build(cfg, store, NOW) for g in groups(cfg)}
    assert grps["p-metered"].source() == ("metered-balance", "deepseek", "corral:p-m")
    assert grps["p-metered"].probe() is None
    (metered_obs,) = grps["p-metered"].collect()
    assert metered_obs["balance"]["amount"] == 15.0
    assert calls_http[0][0].get_header("Authorization") == "Bearer " + FIXTURE_KEY

    assert grps["p-cmd"].probe() is None
    assert grps["p-cmd"].collect() == [cmd_row]
    cmd_call = next(kw for argv, kw in calls_proc if argv == ["custom-probe"])
    assert cmd_call["env"]["CORRAL_API_KEY"] == FIXTURE_KEY


def test_app31_collect_force_clears_poll_state_only_for_selected(
    project, tmp_path, monkeypatch, capsys
):
    """APP-31: collect --only <collector> --force clears POLL_STATE only for selected sources and respects claim_poll."""
    _, db, write = project
    claude_dir = tmp_path / "claude"
    claude_dir.mkdir()
    _write_claude_creds(claude_dir, expires_at=NOW + timedelta(hours=5))
    monkeypatch.setenv("OTHER_KEY", FIXTURE_KEY)
    write(
        {
            "p-claude": _pool(
                {"type": "claude-oauth-usage", "config_dir": str(claude_dir)}
            ),
            "p-other": _pool(
                {
                    "type": "metered-balance",
                    "adapter": "deepseek",
                    "auth_env": "OTHER_KEY",
                },
                kind="metered",
            ),
        }
    )

    # Initial 401 hold-off on claude and live fetch on other
    _fake_http(
        monkeypatch,
        [
            HTTPError(
                "https://api.anthropic.com/api/oauth/usage",
                401,
                "unauthorized",
                {},
                io.BytesIO(b""),
            ),
            {"balance_infos": [{"currency": "USD", "total_balance": "9.00"}]},
        ],
    )
    assert main(["quota", "collect"]) == 1
    capsys.readouterr()

    # Advance 10s: within 1h hold-off, without --force claude does NOT poll HTTP again
    monkeypatch.setattr(cli, "utc_now", lambda: NOW + timedelta(seconds=10))
    calls = _fake_http(
        monkeypatch, {"five_hour": {"utilization": 12, "resets_at": RESET}}
    )
    assert main(["quota", "collect", "--only", "p-claude"]) == 1
    capsys.readouterr()
    assert len(calls) == 0

    # With --force, claude clears its POLL_STATE and polls live while p-other keeps its POLL_STATE
    store = QuotaStore(Store(db))
    other_source = ("metered-balance", "deepseek", "OTHER_KEY")
    assert store.poll_sample(other_source) is not None
    assert main(["quota", "collect", "--only", "p-claude", "--force"]) == 0
    assert capsys.readouterr().out.strip() == "p-claude live ok"
    assert len(calls) == 1
    assert store.poll_sample(other_source) is not None


def test_app31_collect_force_still_respects_claim_poll_concurrency(
    project, tmp_path, monkeypatch
):
    """APP-31: after --force clears POLL_STATE, an active claim_poll reservation still guards concurrency."""
    _, db, write = project
    claude_dir = tmp_path / "claude"
    claude_dir.mkdir()
    _write_claude_creds(claude_dir, expires_at=NOW + timedelta(hours=5))
    cfg = load_quota_config(
        write(
            {
                "p-claude": _pool(
                    {"type": "claude-oauth-usage", "config_dir": str(claude_dir)}
                )
            }
        )
    )
    store = QuotaStore(Store(db))
    collector = groups(cfg)[0].build(cfg, store, NOW)

    store.clear_poll(collector.source())
    claimed, _ = store.claim_poll(collector.source(), NOW, timedelta(minutes=5))
    assert claimed is True
    # Concurrent runner within interval sees active in-flight reservation (sample=None) and skips I/O
    calls = _fake_http(
        monkeypatch, {"five_hour": {"utilization": 10, "resets_at": RESET}}
    )
    assert collector.collect() == []
    assert calls == []


def test_app32_claude_exposes_metadata_in_check_json_only(
    project, tmp_path, monkeypatch, capsys
):
    """APP-32: claude-oauth-usage exposes expires_at, renewable and account_hint via check --json only."""
    _, db, write = project
    claude_dir = tmp_path / "claude"
    claude_dir.mkdir()
    expiry = NOW + timedelta(hours=6)
    _write_claude_creds(
        claude_dir, expires_at=expiry, refresh=FIXTURE_REFRESH, sub_type="max"
    )
    write(
        {
            "p-claude": _pool(
                {"type": "claude-oauth-usage", "config_dir": str(claude_dir)}
            )
        }
    )
    _fake_http(monkeypatch, {"five_hour": {"utilization": 25, "resets_at": RESET}})

    assert main(["quota", "check", "--json"]) == 0
    (entry,) = json.loads(capsys.readouterr().out)
    assert entry["expires_at"] == iso(expiry)
    assert entry["renewable"] is True
    assert entry["account_hint"] == "max"

    assert main(["quota", "collect"]) == 0
    capsys.readouterr()
    assert main(["quota", "snapshot", "--json"]) == 0
    snap = json.loads(capsys.readouterr().out)
    for forbidden_key in ("expires_at", "renewable", "account_hint"):
        assert forbidden_key not in json.dumps(snap)
