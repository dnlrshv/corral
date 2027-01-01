"""Quota collection, local history and aggregation commands."""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

import yaml

from corral.config import find_config_file, load_config
from corral.execution.store import Store, StoreSchemaError
from corral.quota.aging import snapshot as quota_snapshot
from corral.quota.check import check_credentials
from corral.quota.collectors import groups
from corral.quota.collectors.base import observation
from corral.quota.collectors.cached import CachedProvider
from corral.quota.config import QuotaConfig, load_quota_config, user_config_path
from corral.quota.push import push_observations
from corral.quota.schema import SCHEMA_VERSION, UTC, Diagnostic, QuotaError, iso, safe_alias, timestamp
from corral.quota.store import OUTCOMES, QuotaStore, open_store

RUN_GROUPS = {"pool": "pool", "harness": "harness", "model": "requested_model", "role": "role", "tier": "tier"}
USAGE_COUNTS = ("fresh_input", "cached_input", "cache_writes", "output", "reasoning", "turns")


def utc_now() -> datetime:
    return datetime.now(UTC)


def _local_state() -> Path:
    path = os.environ.get("XDG_STATE_HOME")
    return (Path(path) if path and Path(path).is_absolute()
            else Path.home() / ".local" / "state") / "corral"


def _options(parser, default, command: str | None = None) -> None:
    lookup = {"own": "Path to corral.yaml (default: your own configuration only)",
              "store": "Accepted but not needed: this command reads only the Store"}.get(
        command, "Path to corral.yaml (default: your own configuration, then the nearest above cwd)")
    parser.add_argument("--config", type=Path, default=default, help=lookup)
    parser.add_argument("--state", type=Path, default=default,
                        help="Corral state directory containing controller.sqlite")


def add_quota_parser(sub) -> None:
    quota = sub.add_parser("quota", help="Collect quota, rank pools, and route tasks across subscriptions")
    _options(quota, None)
    commands = quota.add_subparsers(dest="quota_command", required=True)
    init = commands.add_parser("init", help="Write a quota setup for the agents signed in on this machine")
    init.add_argument("--dry-run", action="store_true", help="Print what would be written and write nothing")
    init.set_defaults(handler=_run)
    collect = commands.add_parser("collect", help="Collect quota without making model calls")
    collect.add_argument("--only", help="Select a collector name or type")
    collect.add_argument("--force", action="store_true",
                         help="Clear cached poll cooldowns for selected sources before collecting")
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
    bank = commands.add_parser("bank", help="Manage manually banked resets")
    expect = commands.add_parser("expect-reset", help="Manage expected ad-hoc resets")
    for parser, option in ((bank, "--expires"), (expect, "--at")):
        parser.add_argument("pool", nargs="?")
        action = parser.add_mutually_exclusive_group(required=True)
        action.add_argument(option, dest="reset_time",
                            help="Timezone-qualified ISO timestamp" +
                            (" or +12h, +2d, +90m" if parser is expect else ""))
        action.add_argument("--clear", action="store_true")
        action.add_argument("--list", action="store_true")
    bank.add_argument("--count", type=int, help="Number of credits to add (default 1)")
    bank.add_argument("--refills", help="Comma-separated constraint IDs (default: all)")
    bank.add_argument("--gives-back", metavar="WEEKLY=SCOPED",
                      help="Credit a scoped constraint's usage back to a weekly constraint")
    snapshot = commands.add_parser("snapshot", help="Show the latest stored observation per pool")
    snapshot.add_argument("--json", action="store_true")
    check = commands.add_parser("check", help="Validate config and check local collector readiness")
    check.add_argument("--json", action="store_true", help="Print local credential state as JSON")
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
    outcome = commands.add_parser("outcome", help="Record whether the work of one run was any good")
    outcome.add_argument("job", help="Job ID from the status line of `quota run`")
    outcome.add_argument("attempt", type=int)
    outcome.add_argument("outcome", choices=OUTCOMES)
    runs = commands.add_parser("runs", help="Summarise recorded runs")
    runs.add_argument("--by", default="pool", help=f"Comma-separated groups: {', '.join(RUN_GROUPS)} (default: pool)")
    runs.add_argument("--since", help="Only runs started since: 14d, 12h, 90m or an ISO timestamp")
    runs.add_argument("--task-key", help="Only runs with this task key")
    runs.add_argument("--format", choices=("text", "json"), default="text")
    serve = commands.add_parser("serve", help="Serve the private quota HTTP API")
    serve.add_argument("--bind", help="Listen on this host (default: 127.0.0.1)")
    serve.add_argument("--port", type=int, help="Listen on this port (default: 8787)")
    from corral.quota.run import add_run_parser

    run_parser = add_run_parser(commands)
    for parser in (collect, record, refusal, bank, expect, snapshot, check, advise, assign,
                   outcome, runs, serve, run_parser):
        _options(parser, argparse.SUPPRESS,
                 "own" if parser in (run_parser, collect) else "store" if parser in (outcome, runs) else None)
        parser.set_defaults(handler=_run)


def _registry(path: Path | None, *, discover: bool = True) -> QuotaConfig:
    checked = []
    try:
        if path is None:
            user = user_config_path()
            checked.append(str(user))
            if user.exists():
                path = user
            elif not discover:
                raise QuotaError("no user configuration")
            else:
                cwd = Path.cwd()
                checked.append(f"corral.yaml in {cwd} and its ancestors")
                path = find_config_file(cwd)
                if path is None:
                    raise QuotaError("no corral.yaml found")
                checked.append(str(path))
        else:
            checked.append(str(path))
            path = path.expanduser()
        config = load_config(path)
        quota_file = config.root / Path(config.quota_file).expanduser()
        checked.append(str(quota_file))
        return load_quota_config(quota_file)
    except QuotaError as exc:
        detail = str(exc)
    except (yaml.YAMLError, OSError, ValueError, RuntimeError):
        detail = "could not load corral configuration"
    raise QuotaError(f"{detail} (checked {', '.join(checked)}). Pass --config PATH.") from None


def _store(args: argparse.Namespace) -> QuotaStore:
    return QuotaStore(open_store((args.state or _local_state()).expanduser() / "controller.sqlite"))


def _run(args: argparse.Namespace) -> int:
    command = args.quota_command
    if command == "run":
        # run reads launch commands only from the user's own configuration (spec 13.6).
        from corral.quota.run import run as run_command

        return run_command(args, (args.state or _local_state()).expanduser() / "controller.sqlite", utc_now)
    try:
        if command == "init":
            from corral.quota.init import init

            if args.config is not None:
                raise QuotaError("init writes only your own configuration and takes no --config")
            return init(dry_run=args.dry_run)
        if command in {"outcome", "runs"}:  # These read only the Store, so they need no configuration.
            store = _store(args)
            if command == "outcome":
                store.append_outcome(args.job, args.attempt, args.outcome, utc_now())
            else:
                _runs(args, store, utc_now())
            return 0
        # collect can run configured commands, so it never uses a repository's configuration (13.6).
        config = _registry(args.config, discover=command != "collect")
        if command == "collect" and args.push and config.aggregator.url is None:
            raise QuotaError("push_url_not_configured")
        now = utc_now()
        if command == "check":
            if args.json:
                state_dir = (args.state or _local_state()).expanduser()
                if state_dir.exists() and not state_dir.is_dir():
                    raise OSError("state path is not a directory")
                db_path = state_dir / "controller.sqlite"
                check_store = QuotaStore(Store(db_path, read_only=True)) if db_path.is_file() else None
                print(json.dumps(check_credentials(config, check_store, now), sort_keys=True))
                return 0
            ready = True
            for group in groups(config):
                diagnostic = group.build(config, None, now).probe()
                ready &= diagnostic is None
                print(group.name, diagnostic.value if diagnostic else "ok")
            if not config.pools:
                print("No quota collectors configured.")
            return 0 if ready else 1
        store = _store(args)
        if command == "collect":
            return _collect(args, config, store)
        if command == "snapshot":
            _snapshot(config, store, now, as_json=args.json)
            return 0
        if command == "advise":
            return _advise(args, config, store, now)
        if command in {"bank", "expect-reset"}:
            _reset_plan(args, config, store, now)
            return 0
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


def _reset_time(value: str) -> datetime:
    try:
        at = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if at.tzinfo is not None:
            return timestamp(iso(at))
    except (ValueError, OverflowError):
        pass
    raise QuotaError("expected a timezone-qualified ISO timestamp")


def _duration(value: str) -> timedelta | None:
    if match := re.fullmatch(r"([0-9]{1,9})([dhm])", value):
        return timedelta(minutes=int(match[1]) * {"d": 1440, "h": 60, "m": 1}[match[2]])
    return None


def _expected_time(value: str, now: datetime) -> datetime:
    if value.startswith("+") and (ahead := _duration(value[1:])) is not None:
        try:
            return now + ahead
        except OverflowError:
            raise QuotaError("expected reset time out of range") from None
    return _reset_time(value)


def _since(value: str, now: datetime) -> datetime:
    if (back := _duration(value)) is None:
        return _reset_time(value)
    try:
        return now - back
    except OverflowError:
        raise QuotaError("--since is out of range") from None


def _summarise(rows: list[dict], by: list[str]) -> list[dict]:
    """One entry per group of attempt records (REC-04)."""
    grouped: dict[tuple, list[dict]] = {}
    for row in rows:
        grouped.setdefault(tuple(row[RUN_GROUPS[name]] for name in by), []).append(row)
    result = []
    for labels, members in sorted(grouped.items(), key=lambda item: [label or "" for label in item[0]]):
        # An attempt without a recorded verdict is unknown, whatever its exit status (REC-03).
        outcomes = Counter(row["outcomes"][-1]["outcome"] if row["outcomes"] else "unknown" for row in members)
        measured = [row["usage"] for row in members if row["usage"] is not None]
        sums = {}
        for name in USAGE_COUNTS:
            counts = [usage[name] for usage in measured if usage[name] is not None]
            if counts:
                sums[name] = {"sum": sum(counts), "runs": len(counts)}
        result.append({
            "group": dict(zip(by, labels)), "n": len(members),
            "end_reasons": dict(Counter(row["end_reason"] or "unfinished" for row in members)),
            "outcomes": dict(outcomes),
            "unknown_usage_share": 1 - len(measured) / len(members),
            "unknown_outcome_share": outcomes["unknown"] / len(members),
            "sums": sums,
        })
    return result


def _runs(args: argparse.Namespace, store: QuotaStore, now: datetime) -> None:
    by = args.by.split(",")
    if not set(by) <= RUN_GROUPS.keys():
        raise QuotaError(f"--by takes any of {', '.join(RUN_GROUPS)}")
    since = _since(args.since, now) if args.since is not None else None
    groups_ = _summarise([row for row in store.runs()
                          if (since is None or timestamp(row["started_at"]) >= since)
                          and args.task_key in (None, row["task_key"])], by)
    if args.format == "json":
        print(json.dumps({"by": by, "groups": groups_}, sort_keys=True))
        return
    if not groups_:
        print("No recorded runs.")
    for item in groups_:
        def counts(name):
            return ", ".join(f"{key} {value}" for key, value in sorted(item[name].items()))
        print(" ".join(f"{key}={value or '-'}" for key, value in item["group"].items()),
              f"n={item['n']}", f"ended: {counts('end_reasons')}", f"outcomes: {counts('outcomes')}",
              f"unknown usage {item['unknown_usage_share']:.0%}",
              f"unknown outcome {item['unknown_outcome_share']:.0%}",
              *(f"{key} {value['sum']} ({value['runs']} runs)" for key, value in item["sums"].items()), sep="  ")


def _reset_plan(args: argparse.Namespace, config: QuotaConfig, store: QuotaStore, now: datetime) -> None:
    banked = args.quota_command == "bank"
    count = getattr(args, "count", None)
    refill_arg = getattr(args, "refills", None)
    give_back_arg = getattr(args, "gives_back", None)
    for option, value in (("--count", count), ("--refills", refill_arg), ("--gives-back", give_back_arg)):
        if value is not None and args.reset_time is None:
            raise QuotaError(f"{option} requires --expires")
    if args.list:
        if args.pool is not None:
            raise QuotaError("--list does not take a pool")
        if banked:
            for pool, credits in store.banked_resets().items():
                if pool in config.pools:
                    for credit in sorted(credits, key=lambda item: item.key):
                        if credit.expires_at > now:
                            scope = [f"refills={','.join(credit.refills)}"] if credit.refills else []
                            if credit.gives_back:
                                scope.append(f"gives-back={'='.join(credit.gives_back)}")
                            print(pool, iso(credit.expires_at), credit.count, *scope)
        else:
            from corral.quota.advice import HISTORY_LIMIT
            from corral.quota.engine import active_expectation, constraint_histories

            expected = {pid: row for pid, row in store.expected_resets().items()
                        if pid in config.pools and timestamp(row["at"]) > now}
            if expected:
                ordered = constraint_histories(
                    {pid: store.history(pid, limit=HISTORY_LIMIT) for pid in config.pools}, now)
                for pool, row in expected.items():
                    at = active_expectation(config, row, config.pools[pool].constraints, ordered, now)
                    if at:
                        print(pool, iso(at))
        return
    if args.pool not in config.pools:
        raise QuotaError("pool is not configured")
    if args.clear:
        store.clear_reset(args.pool, banked=banked)
    elif banked:
        refills = tuple(map(safe_alias, refill_arg.split(","))) if refill_arg is not None else ()
        gives_back = None
        if give_back_arg is not None:
            target, sep, source = give_back_arg.partition("=")
            if not sep:
                raise QuotaError("--gives-back requires WEEKLY=SCOPED")
            gives_back = safe_alias(target), safe_alias(source)
        if not set(refills + (gives_back or ())) <= set(config.pools[args.pool].constraints):
            raise QuotaError("bank reset constraints must be declared by the pool")
        store.bank_reset(args.pool, _reset_time(args.reset_time), 1 if count is None else count, now,
                         refills=refills, gives_back=gives_back)
    else:
        store.expect_reset(args.pool, _expected_time(args.reset_time, now), now)


def _collect(args: argparse.Namespace, config: QuotaConfig, store: QuotaStore) -> int:
    ok = True
    pending = []
    for group in groups(config, args.only):
        collector = group.build(config, store, utc_now())
        rows = (
            collector.collect(force=args.force)
            if isinstance(collector, CachedProvider)
            else collector.collect()
        )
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
                          blocked=blocked, planning_horizons=result.get("planning_horizons"))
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
