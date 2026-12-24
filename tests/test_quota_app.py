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
from corral.quota.collectors import codex_app_server, groups, transport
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
            self.stdin = io.BytesIO()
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

        def terminate(self):
            self.finished = True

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
    monkeypatch.setattr(codex_app_server.subprocess, "Popen", popen)
    monkeypatch.setattr(transport, "read_chunk", read)
    monkeypatch.setattr(codex_app_server, "read_chunk", read)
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
    # The user's own configuration, which `collect` requires.
    (tmp_path / "config").mkdir()
    (tmp_path / "config/corral").symlink_to(repo)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))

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
    assert grps["p-metered"].source() == (
        "metered-balance",
        "deepseek",
        "keychain:corral:p-m",
    )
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


def test_app32_and_app52_account_hint_allowlist(project, tmp_path, monkeypatch, capsys):
    """APP-32, APP-52: account_hint maps known subscription types and returns null for ids or secrets."""
    _, _, write = project
    claude_file_dir = tmp_path / "claude-file"
    claude_file_dir.mkdir()
    expiry = NOW + timedelta(hours=5)
    keychain_payload = {}

    def popen_handler(argv, _kw):
        assert argv[:3] == ["/usr/bin/security", "find-generic-password", "-s"]
        return json.dumps(keychain_payload).encode(), 0

    _fake_popen(monkeypatch, popen_handler)
    write(
        {
            "p-file": _pool(
                {"type": "claude-oauth-usage", "config_dir": str(claude_file_dir)}
            ),
            "p-kc": _pool(
                {"type": "claude-oauth-usage", "keychain_service": "corral:claude-kc"}
            ),
        }
    )

    for known, expected in (
        ("team", "team"),
        (" Max ", "max"),
        ("PRO", "pro"),
        ("enterprise", "enterprise"),
        ("free", "free"),
    ):
        _write_claude_creds(claude_file_dir, expires_at=expiry, sub_type=known)
        keychain_payload.clear()
        keychain_payload["claudeAiOauth"] = {
            "accessToken": FIXTURE_ACCESS,
            "scopes": ["user:profile"],
            "expiresAt": int(expiry.timestamp() * 1000),
            "subscriptionType": known,
        }
        assert main(["quota", "check", "--json"]) == 0
        by_name = {e["collector"]: e for e in json.loads(capsys.readouterr().out)}
        assert by_name["p-file"]["account_hint"] == expected
        assert by_name["p-kc"]["account_hint"] == expected

    id_like = "acct-id-998877665544"
    secret_like = "sk-ant-secret-token-value-1234"
    for bad in (id_like, secret_like):
        _write_claude_creds(claude_file_dir, expires_at=expiry, sub_type=bad)
        keychain_payload["claudeAiOauth"]["subscriptionType"] = bad
        assert main(["quota", "check", "--json"]) == 0
        raw_out = capsys.readouterr().out
        assert bad not in raw_out
        by_name = {e["collector"]: e for e in json.loads(raw_out)}
        assert by_name["p-file"]["account_hint"] is None
        assert by_name["p-kc"]["account_hint"] is None


def test_app22_and_app52_login_env_allowlist(project, tmp_path, monkeypatch, capsys):
    """APP-22, APP-52: login.env emits only allowlisted folder vars and drops arbitrary slash values."""
    _, _, write = project
    claude_dir = tmp_path / "claude"
    codex_dir = tmp_path / "codex"
    agy_dir = tmp_path / "agy"
    bl_dir = tmp_path / "bl"
    for d in (claude_dir, codex_dir, agy_dir, bl_dir):
        d.mkdir()
    _fake_popen(monkeypatch, lambda *_a: (b"", 0))

    write(
        {
            "p-claude": _pool(
                {"type": "claude-oauth-usage", "config_dir": str(claude_dir)},
                launch={
                    "argv": ["claude", "-p"],
                    "env": {
                        "CLAUDE_CONFIG_DIR": "claude-rel",
                        "SERVICE_AUTH": "/x/y",
                        "HOME": str(claude_dir),
                    },
                },
            ),
            "p-codex": _pool(
                {"type": "codex-app-server", "config_dir": str(codex_dir)},
                launch={
                    "argv": ["codex"],
                    "env": {
                        "CODEX_HOME": str(codex_dir),
                        "SERVICE_AUTH": "/x/y",
                        "CLAUDE_CONFIG_DIR": str(claude_dir),
                    },
                },
            ),
            "p-agy": _pool(
                {"type": "antigravity-agy", "home": str(agy_dir)},
                launch={
                    "argv": ["agy"],
                    "env": {"HOME": str(agy_dir), "SERVICE_AUTH": "/x/y"},
                },
            ),
            "p-bl": _pool(
                {"type": "alibaba-token-plan", "binary": "bl", "home": str(bl_dir)},
                launch={
                    "argv": ["bl"],
                    "env": {"HOME": str(bl_dir), "SERVICE_AUTH": "/x/y"},
                },
            ),
        }
    )

    assert main(["quota", "check", "--json"]) == 0
    raw_out = capsys.readouterr().out
    assert "SERVICE_AUTH" not in raw_out
    assert "/x/y" not in raw_out
    by_name = {e["collector"]: e for e in json.loads(raw_out)}
    assert by_name["p-claude"]["login"]["env"] == {"CLAUDE_CONFIG_DIR": "claude-rel"}
    assert by_name["p-codex"]["login"]["env"] == {"CODEX_HOME": str(codex_dir)}
    assert by_name["p-agy"]["login"]["env"] == {"HOME": str(agy_dir)}
    assert by_name["p-bl"]["login"]["env"] == {"HOME": str(bl_dir)}


def test_app31_force_preserves_in_flight_claim(project, tmp_path, monkeypatch, capsys):
    """APP-31: --force skips cooldowns atomically but refuses when an active claim is in flight."""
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

    current = [NOW]
    monkeypatch.setattr(cli, "utc_now", lambda: current[0])
    monkeypatch.setattr(transport, "_tls_context", lambda: None)
    calls = []
    reentered = []

    class Opener:
        def open(self, request, *, timeout):
            calls.append(current[0])
            if len(calls) == 1:
                current[0] = NOW + timedelta(seconds=5)
                assert main(["quota", "collect", "--only", "p-claude", "--force"]) == 0
                reentered.append(capsys.readouterr().out)
                return io.BytesIO(
                    json.dumps(
                        {"five_hour": {"utilization": 33, "resets_at": RESET}}
                    ).encode()
                )
            return io.BytesIO(
                json.dumps(
                    {"five_hour": {"utilization": 44, "resets_at": RESET}}
                ).encode()
            )

    monkeypatch.setattr(transport, "build_opener", lambda *_h: Opener())

    assert main(["quota", "collect", "--only", "p-claude"]) == 0
    out1 = capsys.readouterr().out.strip()
    assert out1 == "p-claude live ok"
    assert reentered == [""]
    assert len(calls) == 1

    store = QuotaStore(Store(db))
    source = groups(cfg)[0].build(cfg, store, NOW).source()
    sample = store.poll_sample(source)
    assert sample is not None
    assert sample["data"]["windows"][0]["reading"]["pct_used"] == 33.0
    assert store.history("p-claude")[0]["constraints"][0]["pct_used"] == 33.0

    # Once the active claim finishes, --force within the 5m interval bypasses cooldown.
    current[0] = NOW + timedelta(seconds=10)
    assert main(["quota", "collect", "--only", "p-claude", "--force"]) == 0
    assert capsys.readouterr().out.strip() == "p-claude live ok"
    assert len(calls) == 2


def test_app30_metered_keychain_and_auth_env_isolated_cache(
    project, monkeypatch, capsys
):
    """APP-30: auth_env: X and keychain_service: X do not share a cache entry across collect runs."""
    _, db, write = project
    monkeypatch.setenv("BILLING_KEY", FIXTURE_KEY + "-env")
    cfg = load_quota_config(
        write(
            {
                "p-env": _pool(
                    {
                        "type": "metered-balance",
                        "adapter": "deepseek",
                        "auth_env": "BILLING_KEY",
                    },
                    kind="metered",
                ),
                "p-kc": _pool(
                    {
                        "type": "metered-balance",
                        "adapter": "deepseek",
                        "keychain_service": "BILLING_KEY",
                    },
                    kind="metered",
                ),
            }
        )
    )
    store = QuotaStore(Store(db))
    grps = {g.name: g.build(cfg, store, NOW) for g in groups(cfg)}
    assert grps["p-env"].source() == ("metered-balance", "deepseek", "BILLING_KEY")

    _fake_popen(monkeypatch, lambda *_a: ((FIXTURE_KEY + "-kc\n").encode(), 0))
    calls = _fake_http(
        monkeypatch,
        [
            HTTPError(
                "https://api.deepseek.com/user/balance",
                401,
                "unauthorized",
                {},
                io.BytesIO(b""),
            ),
            {"balance_infos": [{"currency": "USD", "total_balance": "42.50"}]},
        ],
    )

    assert main(["quota", "collect", "--only", "p-env"]) == 1
    assert capsys.readouterr().out.strip() == "p-env unknown auth_expired"

    monkeypatch.setattr(cli, "utc_now", lambda: NOW + timedelta(seconds=10))
    assert main(["quota", "collect", "--only", "p-kc"]) == 0
    assert capsys.readouterr().out.strip() == "p-kc live ok"
    assert len(calls) == 2
    assert store.latest_per_pool()["p-kc"]["balance"]["amount"] == 42.5


def test_app21_codex_fallback_after_live_poll_reports_unknown(
    project, tmp_path, monkeypatch, capsys
):
    """APP-21: failed codex live poll after a newer live row still reports unknown."""
    _, _, write = project
    codex_dir = tmp_path / "codex"
    sessions = codex_dir / "sessions"
    sessions.mkdir(parents=True)
    rollout_ts = iso(NOW - timedelta(minutes=10))
    rollout_row = {
        "type": "token_count",
        "timestamp": rollout_ts,
        "rate_limits": {
            "primary": {
                "used_percent": 12,
                "resets_at": int((NOW + timedelta(hours=4)).timestamp()),
                "window_minutes": 300,
            }
        },
    }
    (sessions / "rollout-1.jsonl").write_text(json.dumps(rollout_row) + "\n")

    write(
        {"p-codex": _pool({"type": "codex-app-server", "config_dir": str(codex_dir)})}
    )

    live_payload = (
        json.dumps(
            {
                "id": 2,
                "result": {
                    "rateLimits": {
                        "primary": {
                            "usedPercent": 20,
                            "resetsAt": int((NOW + timedelta(hours=4)).timestamp()),
                            "windowDurationMins": 300,
                        }
                    }
                },
            }
        ).encode()
        + b"\n"
    )
    rpc_reply = [b'{"id":1,"result":{}}\n', live_payload]

    def popen_handler(argv, _kw):
        if argv[1:3] == ["login", "status"]:
            return b"", 0
        return b"".join(rpc_reply), 0

    _fake_popen(monkeypatch, popen_handler)

    # 1. Successful live poll
    assert main(["quota", "collect"]) == 0
    assert capsys.readouterr().out.strip() == "p-codex live ok"
    assert main(["quota", "check", "--json"]) == 0
    (entry,) = json.loads(capsys.readouterr().out)
    assert entry["state"] == "ok" and entry["last_error"] is None

    # 2. Failed live poll with older rollout fallback (skipped by OBSERVATION store)
    monkeypatch.setattr(cli, "utc_now", lambda: NOW + timedelta(minutes=5))
    rpc_reply.clear()
    assert main(["quota", "collect"]) == 0
    assert "cached unavailable" in capsys.readouterr().out
    assert main(["quota", "check", "--json"]) == 0
    (entry,) = json.loads(capsys.readouterr().out)
    assert entry["state"] == "unknown" and entry["last_error"] == "unavailable"

    # 3. Recovery live poll clears the error
    monkeypatch.setattr(cli, "utc_now", lambda: NOW + timedelta(minutes=10))
    rpc_reply[:] = [b'{"id":1,"result":{}}\n', live_payload]
    assert main(["quota", "collect"]) == 0
    capsys.readouterr()
    assert main(["quota", "check", "--json"]) == 0
    (entry,) = json.loads(capsys.readouterr().out)
    assert entry["state"] == "ok" and entry["last_error"] is None


def test_app20_bad_claude_expiry_does_not_abort_check_json(project, tmp_path, capsys):
    """APP-20: out-of-range expiresAt (e.g. 0, year 2250, overflow) does not abort check --json."""
    _, _, write = project
    dirs = {}
    for name in ("zero", "far", "overflow", "healthy"):
        d = tmp_path / f"claude-{name}"
        d.mkdir()
        dirs[name] = d

    (dirs["zero"] / ".credentials.json").write_text(
        json.dumps(
            {
                "claudeAiOauth": {
                    "accessToken": FIXTURE_ACCESS,
                    "scopes": ["user:profile"],
                    "expiresAt": 0,
                }
            }
        )
    )
    (dirs["far"] / ".credentials.json").write_text(
        json.dumps(
            {
                "claudeAiOauth": {
                    "accessToken": FIXTURE_ACCESS,
                    "scopes": ["user:profile"],
                    "expiresAt": int(
                        datetime(2250, 1, 1, tzinfo=UTC).timestamp() * 1000
                    ),
                }
            }
        )
    )
    (dirs["overflow"] / ".credentials.json").write_text(
        json.dumps(
            {
                "claudeAiOauth": {
                    "accessToken": FIXTURE_ACCESS,
                    "scopes": ["user:profile"],
                    "expiresAt": 10**20,
                }
            }
        )
    )
    _write_claude_creds(dirs["healthy"], expires_at=NOW + timedelta(hours=5))

    write(
        {
            f"p-{name}": _pool(
                {"type": "claude-oauth-usage", "config_dir": str(dirs[name])}
            )
            for name in ("zero", "far", "overflow", "healthy")
        }
    )

    assert main(["quota", "check", "--json"]) == 0
    by_name = {e["collector"]: e for e in json.loads(capsys.readouterr().out)}
    assert by_name["p-zero"]["state"] == "expired"
    assert by_name["p-far"]["state"] == "ok"
    assert by_name["p-overflow"]["state"] == "missing"
    assert by_name["p-overflow"]["expires_at"] is None
    assert by_name["p-healthy"]["state"] == "ok"
