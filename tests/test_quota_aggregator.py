import json
import secrets
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from http.client import HTTPConnection
from threading import Thread
from types import SimpleNamespace

import pytest

from corral.cli import main
from corral.execution.store import Store
from corral.quota import cli
from corral.quota.config import load_quota_config
from corral.quota.schema import UTC, QuotaError, iso
from corral.quota.server import create_server
from corral.quota.store import QuotaStore
from corral.quota.wire import MAX_BATCH, MAX_BODY, PREFIX

NOW = datetime(2026, 12, 5, 21, tzinfo=UTC)
UNTIL = "2026-12-05T23:10:00Z"
READ_ENV = "CORRAL_TEST_QUOTA_READ"
WRITER_ENV = "CORRAL_TEST_QUOTA_WRITER"
OTHER_WRITER_ENV = "CORRAL_TEST_QUOTA_OTHER_WRITER"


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


def test_advice_missing_is_lazy_and_typed(monkeypatch, request_quota):
    monkeypatch.setitem(sys.modules, "corral.quota.advice", None)
    assert request_quota("/advice") == (401, {"error": "unauthorized"})
    assert request_quota("/advice", token=READ_ENV) == (501, {"error": "advice_unavailable"})
    assert request_quota("/advice?format=invalid", token=READ_ENV) == (400, {"error": "invalid_query"})


def test_advice_calls_optional_adapter_with_raw_history(monkeypatch, request_quota, store):
    refusal = {"schema_version": 1, "observed_at": iso(NOW), "pool": "pool-a",
               "constraint": "acct-a:5h", "until": UNTIL}
    store.append_observation(reading(-1))
    store.append_refusal(refusal)
    result = {"as_of": iso(NOW), "expires_at": UNTIL, "ranking": [
        {"pool": "pool-a", "share": 1, "why": ["On pace."]},
    ]}

    def advise(records, config, now, *, role, context, repo):
        assert records == [reading(-1), refusal]
        assert records.history("pool-a", limit=1) == [reading(-1)]
        assert records.refusals("pool-a") == [refusal]
        assert now == NOW and "pool-a" in config.pools
        assert (role, context, repo) == ("review", "ctx-a", "example-org/repo")
        return result

    monkeypatch.setitem(sys.modules, "corral.quota.advice", SimpleNamespace(advise=advise))
    path = "/advice?role=review&context=ctx-a&repo=example-org%2Frepo"
    assert request_quota(path, token=READ_ENV) == (200, result)
    status, text = request_quota(path + "&format=text", token=READ_ENV)
    assert status == 200
    assert "1. pool-a: ~100% of work. On pace." in text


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
