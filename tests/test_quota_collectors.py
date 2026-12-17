import io
import json
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError, URLError

import pytest

from corral.execution.store import Store
from corral.quota.collectors import codex_app_server, groups, transport
from corral.quota.collectors.base import CollectorError
from corral.quota.config import load_quota_config
from corral.quota.schema import UTC, Diagnostic, QuotaError
from corral.quota.store import POLL_STATE, QuotaStore

NOW = datetime(2026, 12, 5, 21, tzinfo=UTC)
RESET = "2026-12-05T23:10:00Z"
FIXTURE_AUTH = "-".join(("fixture", "credential"))
HTTP_RAW = b"fixture@example.test"


@pytest.fixture(autouse=True)
def deny_real_io(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("collector tried unfaked provider I/O")

    monkeypatch.setattr(transport, "build_opener", forbidden)
    monkeypatch.setattr(transport.subprocess, "Popen", forbidden)
    monkeypatch.setattr(transport.shutil, "which", lambda *_a, **_k: "/tmp/fixture-bin")


@pytest.fixture
def responses():
    return json.loads((Path(__file__).parent / "fixtures/quota/providers.json").read_text())


@pytest.fixture
def setup(tmp_path):
    store = QuotaStore(Store(tmp_path / "store.sqlite"))

    def build(kind, *, when=NOW, use_store=store, pool="pool-a", constraints=None, **options):
        path = tmp_path / "quota.yaml"
        kind_options = {
            "claude-oauth-usage": {"config_dir": "."},
            "codex-app-server": {"config_dir": "."},
            "antigravity-agy": {"home": "."},
            "alibaba-token-plan": {"home": ".", "binary": "./fixture-bin"},
            "metered-balance": {"auth_env": "FIXTURE_AUTH"},
            "command": {"argv": ["read-fixture", "--flag", "x; cat /dev/null"]},
        }.get(kind, {})
        if "keychain_service" in options:
            kind_options.pop("config_dir", None)
        path.write_text(json.dumps({
            "schema_version": 1, "accounts": {"acct-a": {"home_contexts": ["ctx-1"]}},
            "pools": {pool: {
                "kind": "metered" if kind == "metered-balance" else "subscription",
                "account": "acct-a", "constraints": constraints if constraints is not None else [
                    "acct-a:5h", "acct-a:weekly", "acct-a:monthly", "acct-a:extra",
                ],
                "collector": {"type": kind, **kind_options, **options},
            }},
        }))
        config = load_quota_config(path)
        return groups(config)[0].build(config, use_store, when)

    return build, store


def fake_http(monkeypatch, reply):
    requests = []
    monkeypatch.setattr(transport, "_tls_context", lambda: None)

    class Opener:
        def open(self, request, *, timeout):
            requests.append((request, timeout))
            if isinstance(reply, BaseException):
                raise reply
            return io.BytesIO(reply if isinstance(reply, bytes) else json.dumps(reply).encode())

    def build(*handlers):
        assert handlers[0].proxies == {}
        assert handlers[1].redirect_request(None, None, None, None, None, None) is None
        return Opener()

    monkeypatch.setattr(transport, "build_opener", build)
    return requests


def fake_run(monkeypatch, output, *, code=0, error=None):
    calls = []

    class Process:
        def __init__(self):
            self.stdout = io.BytesIO(output)
            self.finished = False

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            pass

        def wait(self, *, timeout=None):
            self.finished = True
            return code

        def kill(self):
            self.finished = True

        def poll(self):
            return code if self.finished else None

    def popen(argv, **kw):
        calls.append((argv, kw))
        assert isinstance(argv, list) and kw["shell"] is False
        assert kw["stderr"] == subprocess.DEVNULL
        return Process()

    def read(stdout, deadline):
        if error:
            raise error
        assert deadline > transport.time.monotonic()
        return stdout.read(8192)

    monkeypatch.setattr(transport.subprocess, "Popen", popen)
    monkeypatch.setattr(transport, "read_chunk", read)
    return calls


def oauth_file(tmp_path, *, expired=False, scope="user:profile"):
    (tmp_path / ".credentials.json").write_text(json.dumps({
        "claudeAiOauth": {
            "scopes": [scope], "accessToken": FIXTURE_AUTH,
            "expiresAt": int((NOW + timedelta(days=-1 if expired else 1)).timestamp()) * 1000,
        },
    }))


def check_failure(plugin, code):
    result, = plugin.collect()
    assert result["confidence"] == "unknown"
    assert result["diagnostic"] == code
    assert result["constraints"] == [] and result["balance"] is None
    assert FIXTURE_AUTH not in json.dumps(result)
    assert HTTP_RAW.decode() not in json.dumps(result)
    return result


def test_claude_file_two_windows_and_store_cache(setup, tmp_path, monkeypatch, responses):
    build, store = setup
    oauth_file(tmp_path)
    calls = fake_http(monkeypatch, responses["claude"])
    plugin = build("claude-oauth-usage")
    assert plugin.probe() is None and not calls
    result, = plugin.collect()
    assert result["confidence"] == "live"
    assert [r["pct_used"] for r in result["constraints"]] == [41, 12.5]
    assert result["constraints"][0]["resets_at"] == RESET
    assert calls[0][0].full_url == "https://api.anthropic.com/api/oauth/usage"
    assert calls[0][0].get_header("Authorization") == "Bearer " + FIXTURE_AUTH
    assert calls[0][0].get_header("Anthropic-beta") == "oauth-2025-04-20"
    assert store.append_observation(result)
    reopened = QuotaStore(Store(store.store.path))
    reopened_result, = build(
        "claude-oauth-usage", when=NOW + timedelta(minutes=4, seconds=59), use_store=reopened,
    ).collect()
    assert reopened_result == {**result, "confidence": "cached"}
    assert not store.append_observation(reopened_result, skip_cached=True)
    build("claude-oauth-usage", when=NOW + timedelta(minutes=5)).collect()
    assert len(calls) == 2
    assert FIXTURE_AUTH not in str(store.store.records(POLL_STATE))
    assert HTTP_RAW.decode() not in str(store.store.records(POLL_STATE))


def test_app33_poll_minutes_spaces_successful_reads(setup, tmp_path, monkeypatch, responses):
    build, _ = setup
    oauth_file(tmp_path)
    calls = fake_http(monkeypatch, responses["claude"])
    build("claude-oauth-usage").collect()
    build("claude-oauth-usage", when=NOW + timedelta(minutes=5), poll_minutes=20).collect()
    assert len(calls) == 2
    cached, = build("claude-oauth-usage", when=NOW + timedelta(minutes=24), poll_minutes=20).collect()
    assert cached["confidence"] == "cached" and len(calls) == 2
    build("claude-oauth-usage", when=NOW + timedelta(minutes=24), poll_minutes=20).collect(force=True)
    assert len(calls) == 3
    build("claude-oauth-usage", when=NOW + timedelta(minutes=44), poll_minutes=20).collect()
    assert len(calls) == 4


@pytest.mark.parametrize(("status", "retry", "minutes"), [
    (429, "60", 20), (429, "900", 20), (429, "3600", 60), (500, None, 5), (401, None, 60),
])
def test_app33_poll_minutes_after_failures(setup, tmp_path, monkeypatch, responses, status, retry, minutes):
    build, _ = setup
    oauth_file(tmp_path)
    fake_http(monkeypatch, HTTPError("https://example.test", status, "private",
                                     {"Retry-After": retry} if retry else {}, None))
    build("claude-oauth-usage", poll_minutes=20).collect()
    calls = fake_http(monkeypatch, responses["claude"])
    due = NOW + timedelta(minutes=minutes)
    build("claude-oauth-usage", when=due - timedelta(seconds=1), poll_minutes=20).collect()
    assert not calls
    build("claude-oauth-usage", when=due, poll_minutes=20).collect()
    assert len(calls) == 1


def test_app33_explicit_default_matches_the_implicit_one(setup):
    build, _ = setup
    assert (build("claude-oauth-usage", poll_minutes=5).options
            == build("claude-oauth-usage").options)


@pytest.mark.parametrize("value", [4.9, 241, "20", True, None])
def test_app33_poll_minutes_is_validated(setup, value):
    build, _ = setup
    with pytest.raises(QuotaError):
        build("claude-oauth-usage", poll_minutes=value)


@pytest.mark.parametrize("utilization", [0.0, 0.9, 1.0])
def test_claude_small_utilization_is_percent_not_fraction(setup, tmp_path, monkeypatch, utilization):
    # Regression: the usage API reports percent, so 1.0 means 1% used, not 100%.
    build, _ = setup
    oauth_file(tmp_path)
    fake_http(monkeypatch, {"seven_day": {"utilization": utilization, "resets_at": RESET}})
    result, = build("claude-oauth-usage").collect()
    assert [r["pct_used"] for r in result["constraints"]] == [utilization]


@pytest.mark.parametrize("selector", ["weekly-fable", "weekly_scoped:fable"])
def test_claude_scoped_windows_join_shares_by_limit_index(setup, tmp_path, monkeypatch, responses, selector):
    build, store = setup
    oauth_file(tmp_path)
    limits = [
        {"kind": "session", "percent": 84, "scope": None},
        {"kind": "weekly_all", "percent": 52, "scope": None},
        {"kind": "weekly_scoped", "percent": 25, "percent_precise": 24.125, "resets_at": RESET,
         "scope": {"model": {"id": "fixture-provider-id", "display_name": " Fable! "}, "surface": None},
         "description": "fixture-provider-description"},
        {"kind": "weekly_scoped", "percent": 11, "resets_at": RESET,
         "scope": {"model": {"display_name": "Another Model"}}},
    ]
    calls = fake_http(monkeypatch, {
        **responses["claude"], "limits": limits, "weekly_scoped_shares": [
            {"limit_index": 3, "used_percent_of_weekly": 0},
            {"limit_index": 2, "used_percent_of_weekly": 12.05, "allowance_percent_of_weekly": 50},
            {"limit_index": True, "used_percent_of_weekly": 100},
        ],
    })
    options = {
        "constraints": ["acct-a:5h", "acct-a:weekly", "acct-a:fable-weekly", "acct-a:other"],
        "windows": {"five_hour": "acct-a:5h", "seven_day": "acct-a:weekly",
                    selector: "acct-a:fable-weekly", "weekly-another-model": "acct-a:other"},
    }
    result, = build("claude-oauth-usage", **options).collect()
    five, weekly, fable, other = result["constraints"]
    assert [r["pct_used"] for r in (five, weekly)] == [41, 12.5]
    assert fable == {"id": "acct-a:fable-weekly", "pct_used": 24.125, "resets_at": RESET,
                     "window_minutes": 10080, "used_percent_of_weekly": 12.05}
    assert other["pct_used"] == 11 and other["used_percent_of_weekly"] == 0
    cached, = build("claude-oauth-usage", when=NOW + timedelta(minutes=1), **options).collect()
    assert cached == {**result, "confidence": "cached"} and len(calls) == 1
    for data in (result, store.store.records(POLL_STATE)):
        for private in ("fixture-provider-id", "fixture-provider-description", "allowance_percent_of_weekly"):
            assert private not in str(data)


@pytest.mark.parametrize("shares", [None, [{"limit_index": 0, "used_percent_of_weekly": 101}],
                                     [{"limit_index": 0, "used_percent_of_weekly": 10}] * 2])
def test_claude_keeps_scoped_window_when_share_is_missing_or_unreliable(setup, tmp_path, monkeypatch, shares):
    oauth_file(tmp_path)
    fake_http(monkeypatch, {"limits": [
        {"kind": "weekly_scoped", "percent": 10, "resets_at": RESET,
         "scope": {"model": {"display_name": "Fable"}}},
    ], "weekly_scoped_shares": shares})
    result, = setup[0]("claude-oauth-usage", constraints=["acct-a:weekly-fable"]).collect()
    reading, = result["constraints"]
    assert reading["pct_used"] == 10
    assert "used_percent_of_weekly" not in reading


def test_claude_keychain_is_explicit_and_isolated(setup, monkeypatch, responses):
    build, _ = setup
    monkeypatch.setenv("OPENAI_API_KEY", "must-not-inherit")
    run = fake_run(monkeypatch, json.dumps({
        "claudeAiOauth": {"accessToken": FIXTURE_AUTH, "scopes": ["user:profile"]}
    }).encode())
    fake_http(monkeypatch, responses["claude"])
    plugin = build("claude-oauth-usage", keychain_service="service-a")
    assert plugin.probe() is None
    result, = plugin.collect()
    assert result["confidence"] == "live"
    assert run[0][0] == ["/usr/bin/security", "find-generic-password", "-s", "service-a", "-w"]
    assert set(run[0][1]["env"]) <= {"PATH", "HOME", "LANG"}


@pytest.mark.parametrize(("status", "retry", "seconds", "diagnostic"), [
    (401, None, 3600, "auth_expired"), (403, None, 3600, "auth_expired"),
    (429, "1200", 1200, "rate_limited"),
    (429, "Sat, 05 Dec 2026 21:20:00 GMT", 1200, "rate_limited"),
])
def test_claude_http_backoff_is_shared_and_persisted(setup, tmp_path, monkeypatch,
                                                       status, retry, seconds, diagnostic):
    build, store = setup
    oauth_file(tmp_path)
    error = HTTPError("https://example.test", status, HTTP_RAW.decode(),
                      {"Retry-After": retry} if retry else {}, io.BytesIO(HTTP_RAW))
    calls = fake_http(monkeypatch, error)
    first = check_failure(build("claude-oauth-usage"), diagnostic)
    assert store.append_observation(first)
    reopened = QuotaStore(Store(store.store.path))
    cached = check_failure(build(
        "claude-oauth-usage", when=NOW + timedelta(seconds=seconds - 1), use_store=reopened,
    ), diagnostic)
    assert not reopened.append_observation(cached, skip_cached=True)
    assert len(calls) == 1
    calls = fake_http(monkeypatch, {})
    check_failure(build("claude-oauth-usage", when=NOW + timedelta(seconds=seconds)), "no_quota_data")
    assert len(calls) == 1


@pytest.mark.parametrize(("reply", "diagnostic"), [
    (b'{"bad":', "parse_error"),
    ({"five_hour": {"utilization": "text"}}, "parse_error"),
    ({}, "no_quota_data"),
    (URLError(TimeoutError("private detail")), "timeout"),
    (URLError("private detail"), "unavailable"),
    (HTTPError("https://example.test", 302, "private detail", {}, None), "unavailable"),
])
def test_claude_http_failures(setup, tmp_path, monkeypatch, reply, diagnostic):
    oauth_file(tmp_path)
    fake_http(monkeypatch, reply)
    check_failure(setup[0]("claude-oauth-usage"), diagnostic)


@pytest.mark.parametrize(("source", "diagnostic"), [
    ("missing", "no_credential"), ("expired", "auth_expired"), ("malformed", "parse_error"),
    ("no-keychain", "unavailable"), ("slow-keychain", "timeout"), ("rejected-keychain", "no_credential"),
])
def test_claude_local_failures(setup, tmp_path, monkeypatch, source, diagnostic):
    options = {}
    if source == "expired":
        oauth_file(tmp_path, expired=True)
    if source == "malformed":
        (tmp_path / ".credentials.json").write_bytes(HTTP_RAW)
    if source.endswith("keychain"):
        options["keychain_service"] = "service-a"
    if source == "no-keychain":
        monkeypatch.setattr(transport.shutil, "which", lambda *_a, **_k: None)
    if source == "slow-keychain":
        fake_run(monkeypatch, b"", error=subprocess.TimeoutExpired(["fake"], 1))
    if source == "rejected-keychain":
        fake_run(monkeypatch, b"", code=1)
    collector = setup[0]("claude-oauth-usage", **options)
    assert collector.probe() == Diagnostic(diagnostic)
    check_failure(collector, diagnostic)


@pytest.mark.parametrize(("adapter", "url", "amount", "spend"), [
    ("deepseek", "https://api.deepseek.com/user/balance", 12.34, 1.20),
    ("moonshot", "https://api.moonshot.ai/v1/users/me/balance", 10.25, None),
])
def test_metered_store_cache_shared_by_source(setup, monkeypatch, responses, adapter, url, amount, spend):
    build, store = setup
    monkeypatch.setenv("FIXTURE_AUTH", FIXTURE_AUTH)
    calls = fake_http(monkeypatch, responses[adapter])
    plugin = build("metered-balance", adapter=adapter)
    assert plugin.probe() is None and not calls
    row, = plugin.collect()
    assert calls[0][0].full_url == url
    assert row["balance"] == {"amount": amount, "currency": "USD", "mtd_spend": spend}
    assert row["constraints"] == []
    assert store.append_observation(row)
    reopened = QuotaStore(Store(store.store.path))
    cached, = build(
        "metered-balance", adapter=adapter, pool="pool-b", name="reader-b", use_store=reopened,
        when=NOW + timedelta(minutes=59, seconds=59),
    ).collect()
    assert cached["confidence"] == "cached" and cached["observed_at"] == row["observed_at"]
    assert cached["balance"] == row["balance"] and len(calls) == 1
    build("metered-balance", adapter=adapter, when=NOW + timedelta(hours=1)).collect()
    assert len(calls) == 2


@pytest.mark.parametrize(("adapter", "reply", "diagnostic"), [
    ("deepseek", None, "no_credential"),
    ("moonshot", None, "no_credential"),
    ("deepseek", {}, "parse_error"),
    ("moonshot", {"data": {"available_balance": "not numeric"}}, "parse_error"),
    ("deepseek", {"balance_infos": []}, "no_quota_data"),
    ("deepseek", HTTPError("", 401, "private", {}, None), "auth_expired"),
    ("moonshot", HTTPError("", 429, "private", {}, None), "rate_limited"),
    ("moonshot", URLError("private"), "unavailable"),
    ("deepseek", TimeoutError("private"), "timeout"),
])
def test_metered_failures_are_cached_for_the_hour(setup, monkeypatch, adapter, reply, diagnostic):
    build, _ = setup
    monkeypatch.delenv("FIXTURE_AUTH", raising=False)
    if reply is not None:
        monkeypatch.setenv("FIXTURE_AUTH", FIXTURE_AUTH)
    calls = fake_http(monkeypatch, reply)
    check_failure(build("metered-balance", adapter=adapter), diagnostic)
    check_failure(build("metered-balance", adapter=adapter, when=NOW + timedelta(minutes=59)), diagnostic)
    assert len(calls) == (0 if reply is None else 1)


def test_alibaba_windows_and_exact_child_boundary(setup, monkeypatch, tmp_path, responses):
    monkeypatch.setenv("OPENAI_API_KEY", "must-not-inherit")
    monkeypatch.setenv("DO_NOT_TRACK", "0")
    calls = fake_run(monkeypatch, json.dumps(responses["alibaba"]).encode())
    plugin = setup[0]("alibaba-token-plan")
    assert plugin.probe() is None and not calls
    row, = plugin.collect()
    assert calls[0][0] == [
        str(tmp_path / "fixture-bin"), "usage", "token-plan", "--output", "json",
    ]
    env = calls[0][1]["env"]
    assert set(env) <= {"PATH", "HOME", "LANG", "DO_NOT_TRACK"}
    assert env["DO_NOT_TRACK"] == "1" and env["HOME"] == str(tmp_path)
    short, weekly, monthly = row["constraints"]
    assert short["pct_used"] == 25 and short["window_minutes"] == 300
    assert weekly["pct_used"] == 0 and weekly["window_minutes"] == 10080
    assert monthly["pct_used"] == pytest.approx(84.6786795157933)
    assert monthly["resets_at"] == "2026-12-21T16:00:00Z"
    assert monthly["window_minutes"] is None


def test_alibaba_generic_multi_unit_window(setup, monkeypatch):
    fake_run(monkeypatch, b'{"hasQuotaData":true,"per3DayPercentage":0.44,"per3DayResetTime":1797868800000}')
    row, = setup[0]("alibaba-token-plan", windows={"per3Day": "acct-a:extra"}).collect()
    assert row["constraints"] == [{
        "id": "acct-a:extra", "pct_used": 44, "resets_at": "2026-12-21T16:00:00Z",
        "window_minutes": 4320,
    }]


@pytest.mark.parametrize(("kind", "payload", "exit_code", "error", "diagnostic"), [
    ("alibaba-token-plan", {"hasQuotaData": False, "per1MonthPercentage": 0}, 0, None, "no_quota_data"),
    ("alibaba-token-plan", {"hasQuotaData": True, "per2HourPercentage": 99}, 0, None, "parse_error"),
    ("alibaba-token-plan", {}, 4, None, "unavailable"),
    ("alibaba-token-plan", {}, 0, subprocess.TimeoutExpired(["private"], 1), "timeout"),
    ("antigravity-agy", {"status": "SUCCESS", "command": {"data": {"groups": []}}}, 0, None, "no_quota_data"),
    ("antigravity-agy", {"status": "SUCCESS"}, 0, None, "parse_error"),
    ("antigravity-agy", {"status": "ERROR", "message": "fixture@example.test"}, 0, None, "unavailable"),
    ("antigravity-agy", {}, 0, subprocess.TimeoutExpired(["private"], 1), "timeout"),
    ("command", [], 0, None, "no_quota_data"),
    ("command", {"diagnostic": "fixture@example.test"}, 0, None, "parse_error"),
    ("command", {}, 3, None, "unavailable"),
    ("command", {}, 0, subprocess.TimeoutExpired(["private"], 1), "timeout"),
])
def test_cli_collectors_errors(setup, monkeypatch, kind, payload, exit_code, error, diagnostic):
    fake_run(monkeypatch, json.dumps(payload).encode(), code=exit_code, error=error)
    check_failure(setup[0](kind), diagnostic)


def test_agy_all_groups_and_disabled_window(setup, monkeypatch, responses, tmp_path):
    monkeypatch.setenv("GOOGLE_API_KEY", "must-not-inherit")
    calls = fake_run(monkeypatch, json.dumps(responses["agy"]).encode())
    plugin = setup[0]("antigravity-agy")
    assert plugin.probe() is None and not calls
    row, = plugin.collect()
    assert calls[0][0] == ["agy", "-p", "/quota", "--output-format", "json"]
    assert calls[0][1]["env"]["HOME"] == str(tmp_path)
    assert calls[0][1]["env"]["AGY_CLI_DISABLE_AUTO_UPDATE"] == "true"
    assert "GOOGLE_API_KEY" not in calls[0][1]["env"]
    assert [(item["id"], item["pct_used"]) for item in row["constraints"]] == [
        ("acct-a:5h", 50), ("acct-a:weekly", 12.5),
    ]


@pytest.mark.parametrize("reset", [None, "1970-01-01T00:00:00Z"])
def test_agy_idle_group_without_reset_is_not_an_error(setup, monkeypatch, responses, reset):
    # An idle agy group reports no reset time (null in the data, 1970-01-01 in the text):
    # that means "no reset", and must not fail the whole reading, which would also lose
    # the other groups' windows.
    data = json.loads(json.dumps(responses["agy"]))
    data["command"]["data"]["groups"][1]["buckets"][0]["reset_time"] = reset
    fake_run(monkeypatch, json.dumps(data).encode())
    row, = setup[0]("antigravity-agy").collect()
    assert row["confidence"] == "live" and row["diagnostic"] is None
    five = next(item for item in row["constraints"] if item["id"] == "acct-a:5h")
    assert five["resets_at"] is None and five["pct_used"] == 50


@pytest.mark.parametrize("value", [0, "1970-01-01T00:00:00Z", None])
def test_provider_reset_placeholders(value):
    from corral.quota.collectors.transport import provider_reset

    assert provider_reset(value) is None


def command_reading():
    return {
        "schema_version": 1, "observed_at": "2026-12-05T21:00:00Z",
        "collector": "pool-a", "pool": "pool-a", "kind": "subscription", "confidence": "live",
        "diagnostic": None, "balance": None,
        "constraints": [{"id": "acct-a:5h", "pct_used": 20, "resets_at": RESET, "window_minutes": 300}],
    }


def test_command_argv_and_credential_isolation(setup, monkeypatch):
    row = command_reading()
    monkeypatch.setenv("FIXTURE_AUTH", FIXTURE_AUTH)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "must-not-inherit")
    calls = fake_run(monkeypatch, json.dumps([row]).encode())
    plugin = setup[0]("command", auth_env="FIXTURE_AUTH")
    assert plugin.probe() is None and not calls
    assert plugin.collect() == [row]
    assert calls[0][0] == ["read-fixture", "--flag", "x; cat /dev/null"]
    env = calls[0][1]["env"]
    assert env["FIXTURE_AUTH"] == FIXTURE_AUTH
    assert set(env) <= {"FIXTURE_AUTH", "PATH", "HOME", "LANG"}


def test_command_missing_credential_and_untrusted_output(setup, monkeypatch):
    monkeypatch.delenv("FIXTURE_AUTH", raising=False)
    check_failure(setup[0]("command", auth_env="FIXTURE_AUTH"), "no_credential")
    row = command_reading()
    for payload in (
        [row, row],
        {**row, "collector": "not-my-collector"},
        {**row, "constraints": [{**row["constraints"][0], "id": "undeclared"}]},
        {**row, "balance": {"amount": 90, "currency": "USD", "mtd_spend": None}},
    ):
        fake_run(monkeypatch, json.dumps(payload).encode())
        check_failure(setup[0]("command"), "parse_error")


def fake_rpc(monkeypatch, chunks):
    calls = []

    class Process:
        stdin = io.BytesIO()
        stdout = SimpleNamespace(fileno=lambda: 123)
        terminated = False

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            pass

        def terminate(self):
            self.terminated = True

        def wait(self, *, timeout=None):
            assert self.terminated and timeout == 2

    process = Process()
    monkeypatch.setattr(codex_app_server.subprocess, "Popen", lambda *a, **k: (
        calls.append((a, k)) or process
    ))
    def read(_stdout, _deadline):
        if chunks is None:
            raise CollectorError(Diagnostic.TIMEOUT)
        return chunks.pop(0) if chunks else b""

    monkeypatch.setattr(codex_app_server, "read_chunk", read)
    return process, calls


def test_codex_rpc_all_buckets_and_scoped_process(setup, monkeypatch, responses, tmp_path):
    payload = json.dumps({"id": 2, "result": responses["codex"]}).encode() + b"\n"
    process, calls = fake_rpc(monkeypatch, [
        b'{"id":1,"result":{}}\n{"method":"notification"}\n' + payload[:20], payload[20:],
    ])
    monkeypatch.setenv("OPENAI_API_KEY", "must-not-inherit")
    plugin = setup[0]("codex-app-server", windows={
        "codex/primary": "acct-a:5h", "codex/weekly": "acct-a:weekly", "bucket-extra/5h": "acct-a:extra",
    })
    assert plugin.probe() is None and not calls
    row, = plugin.collect()
    assert [entry["pct_used"] for entry in row["constraints"]] == [41, 12.5, 100]
    assert "provider_exhausted" not in row["constraints"][-1]
    assert row["constraints"][0]["resets_at"] == RESET
    requests = [json.loads(line) for line in process.stdin.getvalue().splitlines()]
    assert [req["method"] for req in requests] == ["initialize", "initialized", "account/rateLimits/read"]
    assert process.terminated and calls[0][0] == (["codex", "app-server"],)
    kwargs = calls[0][1]
    assert kwargs["shell"] is False and kwargs["stderr"] == subprocess.DEVNULL
    assert kwargs["env"]["CODEX_HOME"] == kwargs["env"]["HOME"] == str(tmp_path)
    assert set(kwargs["env"]) <= {"PATH", "HOME", "LANG", "CODEX_HOME"}


def test_codex_keeps_only_available_reset_credit_counts_and_expiries(setup, monkeypatch, responses):
    build, store = setup
    plugin = build("codex-app-server", windows={"codex/primary": "acct-a:5h"})

    def credit(status, hours, reset_type="codexRateLimits"):
        return {"status": status, "resetType": reset_type, "id": "private-credit-id",
                "title": "private title", "description": "private description",
                "grantedAt": NOW.timestamp(), "expiresAt": (NOW + timedelta(hours=hours)).timestamp()}

    raw = responses["codex"] | {"rateLimitResetCredits": {"availableCount": 5, "credits": [
        credit("available", 24), credit("used", 1), credit("available", 0),
        credit("expired", 3), credit("available", 12), credit("available", 1, "other"),
    ]}}
    payload = json.dumps({"id": 2, "result": raw}).encode() + b"\n"
    fake_rpc(monkeypatch, [b'{"id":1,"result":{}}\n', payload])
    row, = plugin.collect()
    store.append_observation(row)
    saved, = store.history("pool-a")
    assert saved["reset_credits"] == {
        "available": 2, "expires_at": ["2026-12-06T09:00:00Z", "2026-12-06T21:00:00Z"],
    }
    assert "private" not in json.dumps(saved)

    raw["rateLimitResetCredits"]["credits"] = [credit("available", n) for n in range(20, 0, -1)]
    monkeypatch.setattr(codex_app_server, "_read_live", lambda *_args: raw)
    row, = plugin.collect()
    assert row["reset_credits"]["available"] == 20
    assert len(row["reset_credits"]["expires_at"]) == 16
    assert row["reset_credits"]["expires_at"][0] == "2026-12-05T22:00:00Z"


@pytest.mark.parametrize(("chunks", "diagnostic"), [
    ([], "unavailable"),
    (None, "timeout"),
    ([b'{"id":1,"error":{"message":"fixture@example.test"}}\n'], "unavailable"),
    ([b'invalid\n'], "parse_error"),
    ([b'{"id":1,"result":{}}\n{"id":2,"result":{}}\n'], "no_quota_data"),
])
def test_codex_rpc_failures_without_rollout(setup, monkeypatch, chunks, diagnostic):
    process, _ = fake_rpc(monkeypatch, chunks)
    check_failure(setup[0]("codex-app-server"), diagnostic)
    assert process.terminated


def test_codex_fallback_uses_newest_valid_record_and_its_own_age(setup, monkeypatch, tmp_path):
    build, store = setup
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    fake_rpc(monkeypatch, [])
    for n, at in enumerate(("20:10:00", "20:50:00", "20:05:00", "21:20:00")):
        body = {"type": "token_count", "rate_limits": {"primary": {
            "used_percent": n + 1, "resets_at": 1796512200, "window_minutes": 300,
        }}}
        stamp = f"2026-12-05T{at}Z"
        row = ({"type": "event_msg", "timestamp": stamp, "payload": body} if n % 2 else
               {**body, "timestamp": stamp})
        (sessions / f"rollout-{n}.jsonl").write_text(json.dumps(row) + "\ninvalid\n")
    for n in range(6):
        (sessions / f"rollout-empty-{n}.jsonl").write_text("{}\n")
    row, = build("codex-app-server").collect()
    assert row["confidence"] == "cached" and row["diagnostic"] == "unavailable"
    assert row["observed_at"] == "2026-12-05T20:50:00Z"
    assert row["constraints"][0]["pct_used"] == 2
    assert "reset_credits" not in row
    assert store.append_observation(row)
    assert not store.append_observation(row, skip_cached=True)


def test_manual_plugin_probes_without_running_or_storing(setup):
    plugin = setup[0]("manual", use_store=None)
    assert plugin.probe() is None
    assert plugin.collect() == []


def test_local_output_overflow_is_classified_before_json_parse(setup, monkeypatch):
    fake_run(monkeypatch, b"x" * (transport.MAX_RESPONSE_BYTES + 1))
    check_failure(setup[0]("command"), "parse_error")
