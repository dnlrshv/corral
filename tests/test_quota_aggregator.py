import json
import secrets
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import datetime, timedelta
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from types import SimpleNamespace

import pytest

from corral.cli import main
from corral.execution.store import Store
from corral.quota import cli
from corral.quota.collectors.base import window
from corral.quota.collectors.claude_oauth_usage import ClaudeOAuthUsage
from corral.quota.config import load_quota_config
from corral.quota.push import push_observations
from corral.quota.schema import UTC, QuotaError, iso
from corral.quota.server import _Handler, create_server
from corral.quota.store import QuotaStore
from corral.quota.wire import MAX_BATCH, MAX_BODY, PREFIX

NOW = datetime(2026, 12, 5, 21, tzinfo=UTC)
UNTIL = "2026-12-05T23:10:00Z"
READ_ENV = "CORRAL_TEST_QUOTA_READ"
WRITER_ENV = "CORRAL_TEST_QUOTA_WRITER"
OTHER_WRITER_ENV = "CORRAL_TEST_QUOTA_OTHER_WRITER"
PUSH_ENV = "CORRAL_TEST_QUOTA_PUSH"


def reading(minutes=0, **changes):
    return {
        "schema_version": 1, "observed_at": iso(NOW + timedelta(minutes=minutes)),
        "collector": "reader-a", "pool": "pool-a", "kind": "subscription",
        "confidence": "live", "diagnostic": None,
        "constraints": [{
            "id": "acct-a:5h", "pct_used": 41, "resets_at": UNTIL, "window_minutes": 300,
        }],
        "balance": None, **changes,
    }


@pytest.fixture
def setup(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "corral.yaml").write_text("quota_file: quota.yaml\n")
    monkeypatch.chdir(repo)
    monkeypatch.setattr(cli, "utc_now", lambda: NOW)
    db_path = tmp_path / "aggregator" / "controller.sqlite"
    pool = {
        "account": "acct-a", "kind": "subscription",
        "constraints": ["acct-a:5h"], "collector": {"type": "manual"},
    }
    document = {
        "schema_version": 1, "accounts": {"acct-a": {"home_contexts": ["ctx-a"]}},
        "pools": {"pool-a": pool, "pool-b": {**pool}},
        "aggregator": {
            "port": 0, "read_token_env": READ_ENV,
            "writers": {"ws-a": {"token_env": WRITER_ENV, "pools": ["pool-a"]},
                        "ws-b": {"token_env": OTHER_WRITER_ENV, "pools": ["pool-b"]}},
        },
    }
    tokens = {name: secrets.token_hex(10) for name in (READ_ENV, WRITER_ENV, OTHER_WRITER_ENV)}
    for name, token in tokens.items():
        monkeypatch.setenv(name, token)

    def write():
        (repo / "quota.yaml").write_text(json.dumps(document))

    write()
    return SimpleNamespace(repo=repo, doc=document, write=write,
                           db_path=db_path, tokens=tokens)


@pytest.fixture
def store(setup):
    return QuotaStore(Store(setup.db_path))


@pytest.fixture
def running(setup, store, capsys):
    config = load_quota_config(setup.repo / "quota.yaml")
    with create_server(config, store, now=lambda: NOW) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join(timeout=5)
            assert not thread.is_alive()
    with store.store.transaction() as db:
        records = db.execute("SELECT kind,key,value FROM records").fetchall()
    captured = capsys.readouterr()
    artifacts = repr(records) + captured.out + captured.err
    if any(token in artifacts for token in setup.tokens.values()):
        pytest.fail("credential escaped into the Store or console", pytrace=False)


@pytest.fixture
def request_quota(running, setup):
    def request(path, *, json_body=None, raw=None, token=None, content_type="application/json", method=None):
        headers = {"Content-Type": content_type}
        if token:
            headers["Authorization"] = f"Bearer {setup.tokens.get(token, token)}"
        if json_body is not None:
            raw = json.dumps(json_body).encode()
        conn = HTTPConnection("127.0.0.1", running.server_port, timeout=3)
        try:
            conn.request(method or ("GET" if raw is None else "POST"), PREFIX + path, body=raw, headers=headers)
            response = conn.getresponse()
            payload = response.read().decode()
            if any(value in payload or value in str(response.headers) for value in setup.tokens.values()):
                pytest.fail("credential escaped into the HTTP response", pytrace=False)
            assert response.getheader("Access-Control-Allow-Origin") is None
            content = json.loads(payload) if response.getheader("Content-Type") == "application/json" else payload
            return response.status, content
        finally:
            conn.close()

    return request


def test_writer_and_read_auth(request_quota, setup, monkeypatch):
    for token in (None, "wrong-token", READ_ENV):
        assert request_quota("/observations", json_body=reading(), token=token) == (
            401, {"error": "unauthorized"},
        )
    assert request_quota("/observations", json_body=reading(pool="pool-b"), token=WRITER_ENV) == (
        200, {"accepted": 0, "duplicates": 0, "rejected": [{"index": 0, "code": "pool_not_permitted"}]},
    )
    assert request_quota("/observations", json_body=reading(pool="pool-b"), token=OTHER_WRITER_ENV)[1][
        "accepted"
    ] == 1
    assert request_quota("/observations", json_body=reading(collector=setup.tokens[READ_ENV]), token=WRITER_ENV) == (
        200, {"accepted": 0, "duplicates": 0, "rejected": [{"index": 0, "code": "invalid_observation"}]},
    )
    for token in (None, "wrong-token", WRITER_ENV):
        assert request_quota("/snapshot", token=token) == (401, {"error": "unauthorized"})

    monkeypatch.setenv(READ_ENV, "changed-after-start")
    assert request_quota("/snapshot", token="changed-after-start")[0] == 401
    assert request_quota("/snapshot", token=READ_ENV)[0] == 200


def test_request_sizes_types_and_batch_processing(request_quota, store):
    def post(**kwargs):
        return request_quota("/observations", token=WRITER_ENV, **kwargs)

    assert post(raw=b" " * (MAX_BODY + 1)) == (413, {"error": "body_too_large"})
    assert post(json_body=[{}] * (MAX_BATCH + 1)) == (413, {"error": "batch_too_large"})
    assert post(json_body=reading(), content_type="text/plain") == (415, {"error": "unsupported_content_type"})
    assert post(raw=b'{"a": 1, "a": 2}') == (400, {"error": "invalid_json"})

    assert post(json_body=reading(), content_type="application/json; charset=utf-8") == (
        200, {"accepted": 1, "duplicates": 0, "rejected": []},
    )
    assert post(json_body=[
        reading(1), reading(unknown_field=True), reading(-1), reading(),
        reading(confidence="cached"), reading(2, kind="rate_limit_only"),
    ]) == (200, {"accepted": 1, "duplicates": 1, "rejected": [
        {"index": 1, "code": "invalid_observation"},
        {"index": 2, "code": "non_monotonic_observed_at"},
        {"index": 4, "code": "non_monotonic_observed_at"},
        {"index": 5, "code": "invalid_observation"},
    ]})
    assert store.history("pool-a") == [reading(1), reading()]


def test_observation_handler_validates_and_stores_reset_credits_without_transport(setup, store):
    handler = SimpleNamespace(server=SimpleNamespace(
        now=lambda: NOW, config=load_quota_config(setup.repo / "quota.yaml"), store=store,
        auth=SimpleNamespace(check_aliases=lambda *_aliases: None),
    ))
    expiry = "2026-12-05T22:00:00Z"
    row = reading(reset_credits={"available": 1, "expires_at": [expiry]})
    bad = reading(1, reset_credits={"available": 1, "expires_at": [expiry], "id": "private"})
    result = _Handler._observations(handler, [row, bad], frozenset({"pool-a"}))
    assert result == {"accepted": 1, "duplicates": 0, "rejected": [
        {"index": 1, "code": "invalid_observation"},
    ]}
    assert store.history("pool-a") == [row]


def test_simultaneous_replays_append_once(request_quota, store):
    def post(_):
        status, payload = request_quota("/observations", token=WRITER_ENV, json_body=reading())
        assert status == 200
        assert payload["rejected"] == []
        return payload["accepted"], payload["duplicates"]

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert sorted(pool.map(post, range(4))) == [(0, 1)] * 3 + [(1, 0)]
    assert store.history("pool-a") == [reading()]


def test_refusal_snapshot_and_health_round_trip(request_quota, setup, store, capsys):
    refusal = {"pool": "pool-a", "constraint": "acct-a:5h", "until": UNTIL}
    assert request_quota("/refusals", json_body=refusal, token=OTHER_WRITER_ENV) == (
        403, {"error": "pool_not_permitted"},
    )
    assert request_quota("/refusals", json_body={**refusal, "until": iso(NOW)}, token=WRITER_ENV) == (
        400, {"error": "invalid_refusal"},
    )
    assert request_quota("/refusals", json_body=refusal, token=WRITER_ENV) == (200, {"accepted": True})
    assert store.refusals("pool-a") == [{"schema_version": 1, "observed_at": iso(NOW), **refusal}]

    for row in (reading(-12), reading(-10), reading(-1, collector="reader-b")):
        assert request_quota("/observations", json_body=row, token=WRITER_ENV)[1]["accepted"] == 1
    assert main(["quota", "--state", str(setup.db_path.parent), "snapshot", "--json"]) == 0
    assert request_quota("/snapshot", token=READ_ENV) == (200, json.loads(capsys.readouterr().out))
    summary = {
        "collector_count": 2, "pool_count": 1, "pair_count": 2,
        "newest_age_seconds": 60, "oldest_age_seconds": 600,
    }
    for token in (None, WRITER_ENV, "wrong-token"):
        assert request_quota("/healthz", token=token) == (200, summary)
    assert request_quota("/healthz", token=READ_ENV) == (200, {
        **summary, "observations": [
            {"collector": "reader-a", "pool": "pool-a", "observed_at": reading(-10)["observed_at"],
             "age_seconds": 600, "effective_confidence": "cached"},
            {"collector": "reader-b", "pool": "pool-a", "observed_at": reading(-1)["observed_at"],
             "age_seconds": 60, "effective_confidence": "live"},
        ],
    })


def test_advice_requires_read_token_and_valid_query(request_quota):
    assert request_quota("/advice") == (401, {"error": "unauthorized"})
    assert request_quota("/advice?format=invalid", token=READ_ENV) == (400, {"error": "invalid_query"})
    assert request_quota("/advice?unknown=1", token=READ_ENV) == (400, {"error": "invalid_query"})


def test_advice_and_snapshot_use_full_history(request_quota, store):
    # Four readings 20 minutes apart rising 2 points each: a 6 %/h slope needs the history.
    for step in range(4):
        store.append_observation(reading(-60 + 20 * step, constraints=[{
            "id": "acct-a:5h", "pct_used": 30 + 2 * step, "resets_at": UNTIL, "window_minutes": 300,
        }]))
    status, snapshot = request_quota("/snapshot", token=READ_ENV)
    assert status == 200
    derived = {row["pool"]: row["derived"] for row in snapshot["pools"]}["pool-a"]
    # One hour of samples is blended (1/3) with the window-average prior: 36% over 170 minutes.
    blended = 6.0 / 3 + (2 / 3) * 36 / (170 / 60)
    assert derived["constraints"][0]["burn_pct_per_h"] == pytest.approx(blended, abs=1e-3)
    assert derived["constraints"][0]["burn_source"] == "blend"
    status, result = request_quota("/advice?role=review&context=ctx-a", token=READ_ENV)
    assert status == 200 and result["role"] == "review" and result["context"] == "ctx-a"
    assert {row["pool"] for row in result["ranking"]} == {"pool-a", "pool-b"}
    # A refusal on the shared constraint blocks every pool that debits it.
    store.append_refusal({"schema_version": 1, "observed_at": iso(NOW), "pool": "pool-a",
                          "constraint": "acct-a:5h", "until": UNTIL})
    status, result = request_quota("/advice", token=READ_ENV)
    assert [row["pool"] for row in result["blocked"]] == ["pool-a", "pool-b"]
    assert result["ranking"] == []
    status, text = request_quota("/advice?format=text", token=READ_ENV)
    assert status == 200 and text.startswith("Quota advice") and "blocked until" in text


def test_future_observation_is_rejected(request_quota):
    future = reading(60 * 24)
    status, body = request_quota("/observations", json_body=future, token=WRITER_ENV)
    assert status == 200 and body["rejected"] == [{"index": 0, "code": "invalid_observation"}]


@pytest.mark.parametrize("settings", [{}, {"read_token_env": READ_ENV}, {
    "writers": {"ws-a": {"token_env": WRITER_ENV, "pools": ["pool-a"]}},
}])
def test_cli_refuses_non_loopback_without_both_credentials(settings, setup, capsys):
    setup.doc["aggregator"] = settings
    setup.write()
    assert main(["quota", "serve", "--state", str(setup.db_path.parent), "--bind", "0.0.0.0", "--port", "0"]) == 1
    assert capsys.readouterr().err == "quota: non_loopback_requires_read_token_and_writer\n"


def test_non_loopback_loads_credentials_and_refuses_duplicate_values(setup, store, monkeypatch):
    config = load_quota_config(setup.repo / "quota.yaml")
    with create_server(config, store, bind="0.0.0.0") as server:
        assert server.server_port > 0
    monkeypatch.setenv(OTHER_WRITER_ENV, setup.tokens[WRITER_ENV])
    with pytest.raises(QuotaError, match="aggregator_tokens_must_be_distinct"):
        create_server(config, store, bind="0.0.0.0")
    monkeypatch.delenv(OTHER_WRITER_ENV)
    with pytest.raises(QuotaError, match="aggregator_token_missing_or_invalid"):
        create_server(config, store, bind="0.0.0.0")


@pytest.mark.parametrize("override", [
    False, None, {"unknown_key": "a"}, {"read_token_env": "not-an-env-name"},
    {"port": True}, {"port": 65536}, {"bind": "http://127.0.0.1"},
    {"url": "http://192.168.1.2"}, {"url": "http://public.example"},
    {"url": "http://127.1"}, {"url": "http://100.128.0.1"}, {"url": "http://[::1]junk"},
    {"url": "https://user@example.org"}, {"url": "https://example.org?credential=invalid"},
    {"url": "https://example.org/proxy"}, {"url": "https://example.org:0"},
    {"writers": {"ws-a": {"token_env": WRITER_ENV, "pools": ["unknown"]}}},
    {"writers": {"ws-a": {"token_env": WRITER_ENV, "pools": []}}},
    {"read_token_env": WRITER_ENV, "writers": {"ws-a": {"token_env": WRITER_ENV, "pools": ["pool-a"]}}},
])
def test_aggregator_config_rejects_invalid_settings(setup, override):
    setup.doc["aggregator"] = override
    setup.write()
    with pytest.raises(QuotaError):
        load_quota_config(setup.repo / "quota.yaml")


@pytest.mark.parametrize(("url", "normalized"), [
    ("http://localhost:8787/", "http://127.0.0.1:8787"),
    ("http://[::1]", "http://[::1]"),
    ("http://100.127.255.255:8787", "http://100.127.255.255:8787"),
    ("https://example.org:8787", "https://example.org:8787"),
    ("https://localhost", "https://localhost"),
])
def test_aggregator_config_accepts_supported_origins(setup, url, normalized):
    setup.doc["aggregator"]["url"] = url
    setup.write()
    assert load_quota_config(setup.repo / "quota.yaml").aggregator.url == normalized


def configure_push(setup, port):
    setup.doc["aggregator"].update(url=f"http://127.0.0.1:{port}", push_token_env=PUSH_ENV)
    setup.write()


def collect_push(state):
    return main(["quota", "--state", str(state), "--config", "corral.yaml", "collect", "--push"])


def test_collect_push_writes_locally_first_and_posts_one_batch(running, store, setup, tmp_path, monkeypatch):
    configure_push(setup, running.server_port)
    rows = [reading(), reading(pool="pool-b")]
    command = {"type": "command", "name": "reader-a", "argv": [
        sys.executable, "-c", f"print({json.dumps(rows)!r})",
    ]}
    for pool in setup.doc["pools"].values():
        pool["collector"] = command
    # The server still uses the original registry, but scopes must be loaded at startup.
    # Use two readings from one command and let the receiving writer reject one of them.
    setup.write()
    monkeypatch.setenv(PUSH_ENV, setup.tokens[WRITER_ENV])
    for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.setenv(name, "http://127.0.0.1:1")
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(name, "")
    state = tmp_path / "local"
    received = []
    finish = running.finish_request

    def finish_request(*args):
        local = QuotaStore(Store(state / "controller.sqlite"))
        received.append(local.latest_per_pool())
        finish(*args)

    monkeypatch.setattr(running, "finish_request", finish_request)
    assert collect_push(state) == 1
    assert received == [{"pool-a": rows[0], "pool-b": rows[1]}]
    assert store.latest_per_pool() == {"pool-a": rows[0]}
    if any(token.encode() in (state / "controller.sqlite").read_bytes() for token in setup.tokens.values()):
        pytest.fail("credential escaped into the local Store", pytrace=False)


def test_cached_collect_push_recovers_a_failed_push_without_changing_local_data(
        running, store, setup, tmp_path, monkeypatch, capsys):
    setup.doc["pools"]["pool-a"]["collector"] = {
        "type": "claude-oauth-usage", "name": "reader-a", "config_dir": ".",
    }
    configure_push(setup, running.server_port)
    calls = []

    def fetch(_):
        calls.append(True)
        return {"windows": [asdict(window(("5h",), "5h", 41, UNTIL, 300))]}

    monkeypatch.setattr(ClaudeOAuthUsage, "fetch", fetch)
    monkeypatch.setenv(PUSH_ENV, setup.tokens[READ_ENV])
    state = tmp_path / "local"
    assert collect_push(state) == 1
    assert capsys.readouterr().err == "quota: push_unauthorized\n"
    local = QuotaStore(Store(state / "controller.sqlite"))
    assert local.history("pool-a") == [reading()]
    assert store.history("pool-a") == []

    monkeypatch.setenv(PUSH_ENV, setup.tokens[WRITER_ENV])
    assert collect_push(state) == 0
    assert collect_push(state) == 0
    assert calls == [True]
    assert local.history("pool-a") == store.history("pool-a") == [reading()]


def test_push_does_not_follow_redirects(setup, monkeypatch):
    requests = []

    class Redirect(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            requests.append(self.path)
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(307)
            self.send_header("Location", "/unexpected")
            self.end_headers()

        def do_GET(self):
            requests.append(self.path)
            self.send_response(200)
            self.end_headers()

    with ThreadingHTTPServer(("127.0.0.1", 0), Redirect) as server:
        configure_push(setup, server.server_port)
        config = load_quota_config(setup.repo / "quota.yaml")
        monkeypatch.setenv(PUSH_ENV, setup.tokens[WRITER_ENV])
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            with pytest.raises(QuotaError, match="^push_redirect_refused$"):
                push_observations(config.aggregator, [reading()])
        finally:
            server.shutdown()
            thread.join(timeout=5)
            assert not thread.is_alive()
    assert requests == [PREFIX + "/observations"]
