"""Local quota CLI. No quota routing or aggregator calls."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

import yaml

from corral.config import load_config
from corral.execution.store import Store, StoreSchemaError
from corral.quota.aging import Aging
from corral.quota.collectors import groups
from corral.quota.collectors.base import observation
from corral.quota.config import QuotaConfig, load_quota_config
from corral.quota.schema import SCHEMA_VERSION, UTC, Diagnostic, QuotaError, iso
from corral.quota.store import QuotaStore


def utc_now() -> datetime:
    return datetime.now(UTC)


def _local_state() -> Path:
    path = os.environ.get("XDG_STATE_HOME")
    return (Path(path) if path and Path(path).is_absolute()
            else Path.home() / ".local" / "state") / "corral"


def _options(parser, default) -> None:
    parser.add_argument("--config", type=Path, default=default,
                        help="Path to corral.yaml (default: nearest above cwd)")
    parser.add_argument("--state", type=Path, default=default,
                        help="Corral state directory containing controller.sqlite")


def add_quota_parser(sub) -> None:
    quota = sub.add_parser("quota", help="Collect and inspect local quota readings")
    _options(quota, None)
    commands = quota.add_subparsers(dest="quota_command", required=True)
    collect = commands.add_parser("collect", help="Collect quota without making model calls")
    collect.add_argument("--only", help="Select a collector name or type")
    collect.add_argument("--push", action="store_true", help="Reserved for milestone M3")
    record = commands.add_parser("record", help="Record a manually observed quota reading")
    record.add_argument("pool")
    record.add_argument("constraint")
    record.add_argument("pct_used", type=float)
    record.add_argument("--resets-at", required=True)
    refusal = commands.add_parser("refusal", help="Record a provider-confirmed quota refusal")
    refusal.add_argument("pool")
    refusal.add_argument("--constraint", required=True)
    refusal.add_argument("--until", required=True)
    snapshot = commands.add_parser("snapshot", help="Show the latest stored observation per pool")
    snapshot.add_argument("--json", action="store_true")
    check = commands.add_parser("check", help="Validate config and check local collector readiness")
    for parser in (collect, record, refusal, snapshot, check):
        _options(parser, argparse.SUPPRESS)
        parser.set_defaults(handler=_run)


def _registry(path: Path | None) -> QuotaConfig:
    try:
        config = load_config(path)
        return load_quota_config(config.root / Path(config.quota_file).expanduser())
    except (yaml.YAMLError, OSError, ValueError) as exc:
        if isinstance(exc, QuotaError):
            raise
        raise QuotaError("could not load corral configuration") from None


def _run(args: argparse.Namespace) -> int:
    command = args.quota_command
    try:
        if command == "collect" and args.push:
            raise QuotaError("aggregator not available until M3")
        config = _registry(args.config)
        now = utc_now()
        if command == "check":
            ready = True
            for group in groups(config):
                diagnostic = group.build(config, None, now).probe()
                ready &= diagnostic is None
                print(group.name, diagnostic.value if diagnostic else "ok")
            if not config.pools:
                print("No quota collectors configured.")
            return 0 if ready else 1
        store = QuotaStore(Store((args.state or _local_state()).expanduser() / "controller.sqlite"))
        if command == "collect":
            return _collect(args, config, store)
        if command == "snapshot":
            _snapshot(config, store, now, as_json=args.json)
            return 0
        pool = config.pools.get(args.pool)
        if pool is None or args.constraint not in pool.constraints:
            raise QuotaError("pool or constraint is not configured")
        if command == "record":
            store.append_observation(observation(pool, now, collector="manual", constraints=[{
                "id": args.constraint, "pct_used": args.pct_used, "resets_at": args.resets_at,
                "window_minutes": config.constraints[args.constraint],
            }]))
        else:
            store.append_refusal({
                "schema_version": SCHEMA_VERSION, "pool": pool.id, "constraint": args.constraint,
                "observed_at": iso(now), "until": args.until,
            })
        return 0
    except QuotaError as exc:
        print(f"quota: {exc}", file=sys.stderr)
    except (sqlite3.Error, StoreSchemaError, OSError):
        print("quota: could not access the local Store", file=sys.stderr)
    return 1


def _collect(args: argparse.Namespace, config: QuotaConfig, store: QuotaStore) -> int:
    ok = True
    for group in groups(config, args.only):
        rows = group.build(config, store, utc_now()).collect()
        kind = group.pools[0].collector.type
        for row in rows:
            try:
                written = store.append_observation(
                    row, skip_cached=kind in {"claude-oauth-usage", "metered-balance", "codex-app-server"},
                )
            except QuotaError as exc:
                print(f"quota: {row['pool']}: {exc}", file=sys.stderr)
                ok = False
                continue
            diagnostic = row["diagnostic"]
            if row["confidence"] == "unknown" and diagnostic != Diagnostic.NO_QUOTA_DATA.value:
                ok = False
            print(row["pool"], row["confidence"], diagnostic or "ok",
                  "" if written else "(already observed)")
    return 0 if ok else 1


def _snapshot(config: QuotaConfig, store: QuotaStore, now: datetime, *, as_json: bool) -> None:
    aging = Aging.from_engine(config.engine)
    pools = [aging.snapshot(row, now) for pool, row in store.latest_per_pool().items()
             if pool in config.pools]
    if as_json:
        print(json.dumps({"schema_version": SCHEMA_VERSION, "as_of": iso(now), "pools": pools},
                         sort_keys=True))
        return
    if not pools:
        print("No quota observations.")
    for row in pools:
        details = [f"{item['id']} {item['pct_used']:g}% used"
                   + (f" (resets {item['resets_at']})" if item["resets_at"] else "")
                   for item in row["constraints"]]
        if balance := row["balance"]:
            details.append(f"{balance['amount']:g} {balance['currency']}")
        if row["diagnostic"]:
            details.append(row["diagnostic"])
        print(f"{row['pool']}  {row['effective_confidence']}  {row['age_seconds']:.0f}s old"
              + (f"  {', '.join(details)}" if details else ""))
