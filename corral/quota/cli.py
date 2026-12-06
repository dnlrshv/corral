"""Quota collection, local history and aggregation commands."""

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
from corral.quota.aging import snapshot as quota_snapshot
from corral.quota.collectors import groups
from corral.quota.collectors.base import observation
from corral.quota.config import QuotaConfig, load_quota_config
from corral.quota.push import push_observations
from corral.quota.schema import SCHEMA_VERSION, UTC, Diagnostic, QuotaError, iso, safe_alias, timestamp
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
    collect.add_argument("--push", action="store_true", help="Also send the run to the configured aggregator")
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
    advise = commands.add_parser("advise", help="Rank quota pools for the next piece of work")
    advise.add_argument("--role", help="Task role, used for role_preferences")
    advise.add_argument("--repo", help="owner/name, mapped to a context")
    advise.add_argument("--context", help="Explicit context tag, overriding the repository mapping")
    advise.add_argument("--pin", help="Pool to use regardless of the advice")
    advise.add_argument("--format", choices=("text", "json", "bundle"), default="text",
                        help="bundle: JSON with both the advice and its text (for hooks)")
    advise.add_argument("--no-record", action="store_true",
                        help="Do not remember these targets for damping")
    assign = commands.add_parser("assign", help="Record work routed to a pool")
    assign.add_argument("pool")
    assign.add_argument("--size", type=float, default=1.0, help="Estimated job size (default 1)")
    assign.add_argument("--role")
    assign.add_argument("--context")
    serve = commands.add_parser("serve", help="Serve the private quota HTTP API")
    serve.add_argument("--bind", help="Listen on this host (default: 127.0.0.1)")
    serve.add_argument("--port", type=int, help="Listen on this port (default: 8787)")
    from corral.quota.run import add_run_parser

    run_parser = add_run_parser(commands)
    for parser in (collect, record, refusal, snapshot, check, advise, assign, serve, run_parser):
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
    if command == "run":
        # run reads launch commands only from the user's own configuration (spec 13.6).
        from corral.quota.run import run as run_command

        return run_command(args, (args.state or _local_state()).expanduser() / "controller.sqlite", utc_now)
    try:
        config = _registry(args.config)
        if command == "collect" and args.push and config.aggregator.url is None:
            raise QuotaError("push_url_not_configured")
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
        if command == "advise":
            return _advise(args, config, store, now)
        if command == "assign":
            if args.pool not in config.pools:
                raise QuotaError("pool is not configured")
            store.append_assignment(args.pool, args.size, now, role=args.role, context=args.context)
            return 0
        if command == "serve":
            from corral.quota.server import create_server

            with create_server(config, store, bind=args.bind, port=args.port, now=utc_now) as server:
                print(f"Quota server listening on {server.server_address[0]} port {server.server_port}", flush=True)
                try:
                    server.serve_forever()
                except KeyboardInterrupt:
                    pass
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
    pending = []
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
            if args.push:
                if written:
                    pending.append(row)
                else:
                    # A cached repeat can recover a missed push. Send the immutable
                    # local reading, not the collector's relabelled copy or an older fallback.
                    latest = store.history(row["pool"], limit=1)
                    if latest and latest[0]["observed_at"] == row["observed_at"]:
                        pending.append(latest[0])
    if args.push:
        push_observations(config.aggregator, pending)
    return 0 if ok else 1


def _advise(args: argparse.Namespace, config: QuotaConfig, store: QuotaStore, now: datetime) -> int:
    from corral.quota.advice import advise, render_text
    from corral.quota.engine import EngineParams, Request, effective_mode, resolve_context

    if args.pin and args.pin not in config.pools:
        raise QuotaError("pinned pool is not configured")
    request = Request(
        role=safe_alias(args.role) if args.role is not None else None,
        context=safe_alias(args.context) if args.context is not None else None,
        repo=safe_alias(args.repo) if args.repo is not None else None,
    )
    context = resolve_context(config, request)
    # Holds are keyed by mode too, so a repository exception never reuses pooled targets.
    scope = f"{args.role or '-'}|{context or '-'}|{effective_mode(config, request)}"
    if args.repo:
        scope += f"|{args.repo}"
    params = EngineParams.from_engine(config.engine)
    previous = None
    last = None if args.pin else store.last_advice(scope)
    age = (now - timestamp(last["as_of"])).total_seconds() if last else None
    if age is not None and age <= params.damping_memory_minutes * 60:
        previous = last["targets"]
    # One damping step per tick: frequent callers (hooks) must not compound the move.
    within_tick = age is not None and age < params.damping_tick_minutes * 60 and "expires_at" in last
    result = advise(store, config, now, role=args.role, context=context, repo=args.repo,
                    pin=args.pin, previous=previous, hold=last if within_tick else None)
    blocked = [row["pool"] for row in result["blocked"]]
    if args.pin or args.no_record or not result["targets"]:
        pass
    elif result["held"]:
        # Same targets within the tick: remember a shortened deadline so they cannot be
        # re-issued past it (only if that publication is still the stored one).
        store.shorten_advice(scope, last["as_of"], result["expires_at"])
    else:
        store.save_advice(scope, now, result["targets"], expires_at=result["expires_at"],
                          blocked=blocked)
    if args.format == "json":
        print(json.dumps(result, sort_keys=True))
    elif args.format == "bundle":
        print(json.dumps({"advice": result, "text": render_text(result)}, sort_keys=True))
    else:
        print(render_text(result))
    return 0


def _snapshot(config: QuotaConfig, store: QuotaStore, now: datetime, *, as_json: bool) -> None:
    snapshot = quota_snapshot(config, store, now)
    if as_json:
        print(json.dumps(snapshot, sort_keys=True))
        return
    pools = snapshot["pools"]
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
