import json
from copy import deepcopy
from datetime import datetime, timedelta
from threading import Barrier, Thread

import pytest

from corral.execution.store import Store
from corral.quota.aging import Aging
from corral.quota.config import load_quota_config
from corral.quota.schema import MAX_OBSERVATION_BYTES, UTC, QuotaError, load_json, validate_observation
from corral.quota.store import OBSERVATION, REFUSAL, QuotaStore

NOW = datetime(2026, 12, 5, 21, tzinfo=UTC)


def reading(**changes):
    return {
        "schema_version": 1, "observed_at": "2026-12-05T21:00:00Z", "collector": "reader-a",
        "pool": "pool-a", "kind": "subscription", "confidence": "live", "diagnostic": None,
        "constraints": [{
            "id": "acct-a:5h", "pct_used": 41, "resets_at": "2026-12-05T23:10:00Z",
            "window_minutes": 300, "provider_exhausted": False,
        }],
        "balance": None, **changes,
    }


@pytest.mark.parametrize("changes", [
    {"plan_type": "x"},
    {"constraints": [{"id": "a", "pct_used": 1, "resets_at": None, "window_minutes": 1, "hard": 1}]},
    {"confidence": "provider text"},
    {"diagnostic": "provider text"},
    {"collector": "Bearer " + "x" * 20},
    {"pool": "sk-" + "abcdefghijklmnop"},
    {"collector": "user" + "@example.test"},
    {"pool": "org-" + "A" * 20},
    {"pool": "f4f11cd2-29eb-4528-bd54-35c98332e9d9"},
    {"pool": "p" * MAX_OBSERVATION_BYTES},
    {"schema_version": True},
    {"observed_at": "2026-12-05T21:00:00"},
    {"observed_at": "2026-02-30T21:00:00Z"},
])
def test_schema_rejects_bad_payload(changes):
    with pytest.raises(QuotaError) as error:
        validate_observation(reading(**changes))
    for value in changes.values():
        if isinstance(value, str):
            assert value not in str(error.value)


@pytest.mark.parametrize("field,value", [
    ("pct_used", 101), ("pct_used", True), ("pct_used", float("nan")), ("pct_used", -1),
    ("window_minutes", True), ("provider_exhausted", "false"), ("id", "token=" + "abcdef"),
])
def test_constraint_types(field, value):
    entry = reading()
    entry["constraints"][0][field] = value
    with pytest.raises(QuotaError):
        validate_observation(entry)


@pytest.mark.parametrize("value", [0, 11.125, 100])
def test_optional_weekly_share_round_trips_in_schema_v1(value):
    row = reading()
    assert "used_percent_of_weekly" not in validate_observation(row)["constraints"][0]
    row["constraints"][0]["used_percent_of_weekly"] = value
    assert validate_observation(row) == row


@pytest.mark.parametrize("value", [None, True, "10", [], -0.01, 100.01, float("inf"), float("nan")])
def test_invalid_weekly_share_is_rejected(value):
    row = reading()
    row["constraints"][0]["used_percent_of_weekly"] = value
    with pytest.raises(QuotaError):
        validate_observation(row)


def test_metered_balance_and_duplicate_constraints():
    balance = {"amount": -1.50, "currency": "USD", "mtd_spend": None}
    assert validate_observation(reading(kind="metered", constraints=[], balance=balance))["balance"] == balance
    with pytest.raises(QuotaError, match="only metered"):
        validate_observation(reading(balance=balance))
    with pytest.raises(QuotaError, match="currency"):
        validate_observation(reading(kind="metered", balance={**balance, "currency": "personal"}))
    row = reading()
    row["constraints"] *= 2
    with pytest.raises(QuotaError, match="duplicate constraint"):
        validate_observation(row)


def test_normalizes_utc_and_checks_previous_timestamp():
    shifted = reading(observed_at="2026-12-05T22:00:00+01:00")
    assert validate_observation(shifted) == reading()
    with pytest.raises(QuotaError, match="must increase"):
        validate_observation(shifted, previous_observed_at=reading()["observed_at"])


def test_reset_credits_are_optional_and_expiries_are_normalized():
    assert "reset_credits" not in validate_observation(reading())
    expiry = "2026-12-06T01:00:00+02:00"
    credits = {"available": 2, "expires_at": ["2026-12-06T00:00:00Z", expiry]}
    assert validate_observation(reading(reset_credits=credits))["reset_credits"] == {
        "available": 2, "expires_at": ["2026-12-05T23:00:00Z", "2026-12-06T00:00:00Z"],
    }
    empty = {"available": 0, "expires_at": []}
    assert validate_observation(reading(reset_credits=empty))["reset_credits"] == empty


@pytest.mark.parametrize("credits", [
    None, {}, {"available": True, "expires_at": []}, {"available": -1, "expires_at": []},
    {"available": 0, "expires_at": ["2026-12-05T23:00:00Z"]},
    {"available": 1, "expires_at": ["2026-12-05T23:00:00"]},
    {"available": 17, "expires_at": ["2026-12-05T23:00:00Z"] * 17},
    {"available": 1, "expires_at": [], "title": "not part of the wire format"},
])
def test_bad_reset_credits_are_rejected(credits):
    with pytest.raises(QuotaError):
        validate_observation(reading(reset_credits=credits))


def test_json_rejects_size_duplicate_keys_and_nonfinite_values():
    for data in (b'{"a":1,"a":2}', b'NaN', b'Infinity', b'x' * 41):
        with pytest.raises(QuotaError):
            load_json(data, limit=40)


def test_store_append_and_queries(tmp_path):
    raw_store = Store(tmp_path / "state.sqlite")
    store = QuotaStore(raw_store)
    first = reading()
    second = reading(observed_at="2026-12-05T21:00:00.000001Z")
    other = reading(pool="pool-aa", observed_at="2026-12-04T21:00:00Z")
    for entry in first, second, other:
        assert store.append_observation(entry)
    for entry in first, second:
        with pytest.raises(QuotaError, match="must increase"):
            store.append_observation(entry)
    assert not store.append_observation({**first, "confidence": "cached"}, skip_cached=True)
    assert store.latest_per_pool() == {"pool-a": second, "pool-aa": other}
    assert store.history("pool-a") == [second, first]
    assert store.history("pool-a", limit=1) == [second]
    assert store.history("pool-aa") == [other]
    assert store.history("pool-unseen") == []
    assert len(raw_store.records(OBSERVATION)) == 3
    assert store.refusals("pool-a") == []

    refusal = {
        "schema_version": 1, "pool": "pool-a", "constraint": "acct-a:5h",
        "observed_at": first["observed_at"], "until": "2026-12-05T23:00:00Z",
    }
    assert store.append_refusal(refusal)
    assert not store.append_refusal(refusal)
    with pytest.raises(ValueError, match="conflicting idempotency"):
        store.append_refusal({**refusal, "until": "2026-12-05T22:00:00Z"})
    assert store.refusals("pool-a") == [refusal]
    assert store.refusals("pool-aa") == []
    assert list(raw_store.records(REFUSAL).values()) == [refusal]


def test_monotonic_observation_check_is_atomic_across_writers(tmp_path):
    raw_store = Store(tmp_path / "state.sqlite")
    gate = Barrier(2)
    outcomes = []

    def write():
        gate.wait()
        try:
            outcomes.append(QuotaStore(raw_store).append_observation(reading()))
        except QuotaError:
            outcomes.append(False)

    threads = [Thread(target=write) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)
    assert sorted(outcomes) == [False, True]
    assert len(QuotaStore(raw_store).history("pool-a")) == 1


@pytest.mark.parametrize(("minutes", "label"), [
    (0, "live"), (5, "cached"), (30, "estimated"), (120, "stale"), (2880, "unknown"),
])
def test_aging_transitions_and_does_not_modify_original(minutes, label):
    original = reading()
    archived = deepcopy(original)
    result = Aging().snapshot(original, NOW + timedelta(minutes=minutes))
    assert result == {**archived, "age_seconds": minutes * 60, "effective_confidence": label}
    assert original == archived


def test_aging_preserves_lower_starting_confidence_and_clamps_future_age():
    r = reading(confidence="cached")
    assert Aging().snapshot(r, NOW - timedelta(seconds=30))["age_seconds"] == 0
    assert Aging().snapshot(r, NOW)["effective_confidence"] == "cached"
    assert Aging().snapshot(r, NOW + timedelta(days=3))["effective_confidence"] == "unknown"


def config_data():
    first = {
        "account": "acct-a", "kind": "subscription", "constraints": ["acct-a:5h"],
        "profile_pools": ["profile-a"], "collector": {"type": "manual"},
    }
    return {
        "schema_version": 1, "default_context": "ctx-1",
        "contexts": {"repositories": {"example-org/app": "ctx-1"}},
        "accounts": {"acct-a": {"home_contexts": ["ctx-1"]}},
        "pools": {"pool-a": first, "pool-b": {**first, "profile_pools": ["profile-b"]}},
    }


def test_config_shared_constraint_and_future_blocks(tmp_path):
    data = config_data() | {
        "role_preferences": {"review": {"pool-a": 0.5}}, "engine": {"future_key": ["not validated"]},
    }
    path = tmp_path / "quota.yaml"
    path.write_text(json.dumps(data))
    config = load_quota_config(path)
    assert config.accounts == {"acct-a": ("ctx-1",)}
    assert config.contexts == {"example-org/app": "ctx-1"}
    assert config.pools["pool-a"].constraints == config.pools["pool-b"].constraints
    assert config.constraints == {"acct-a:5h": 300}
    assert config.profile_pools == {"profile-a": "pool-a", "profile-b": "pool-b"}
    assert config.role_preferences == {"review": {"pool-a": 0.5}}
    for bad in ([None], {"review": {"missing": 1}}, {"review": {"pool-a": -1}}):
        path.write_text(json.dumps(data | {"role_preferences": bad}))
        with pytest.raises(QuotaError):
            load_quota_config(path)
    assert config.engine == {"future_key": ["not validated"]}
    assert config.aggregator.bind == "127.0.0.1"
    assert config.aggregator.port == 8787


@pytest.mark.parametrize("document", [
    "schema_version: 1\nschema_version: 1\naccounts: {}\npools: {}\n",
    "schema_version: 1\naccounts: {acct-a: {home_contexts: [], home_contexts: []}}\npools: {}\n",
    "schema_version: 1\naccounts: {}\npools: {}\nengine: {same: 1, same: 2}\n",
])
def test_config_rejects_duplicate_keys(tmp_path, document):
    path = tmp_path / "quota.yaml"
    path.write_text(document)
    with pytest.raises(QuotaError, match="duplicate"):
        load_quota_config(path)


@pytest.mark.parametrize(("override", "message"), [
    ({"collector": {"type": "surprise"}}, "unknown quota collector"),
    ({"profile_pools": ["profile-b"]}, "more than one quota pool"),
    ({"account": "acct-d"}, "unknown account"),
    ({"collector": {"type": "alibaba-token-plan", "home": "."}}, "configured binary"),
    ({"collector": {"type": "claude-oauth-usage"}}, "credential source"),
    ({"collector": {"type": "metered-balance", "adapter": "unknown"}}, "unknown metered"),
    ({"collector": {"type": "command", "argv": "run me"}}, "argv list"),
])
def test_config_rejects_invalid_pool(tmp_path, override, message):
    path = tmp_path / "quota.yaml"
    data = config_data()
    data["pools"]["pool-a"].update(override)
    path.write_text(json.dumps(data))
    with pytest.raises(QuotaError, match=message):
        load_quota_config(path)
