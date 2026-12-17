# Quota collection and aggregation

Quota collection is opt-in and does not change which provider runs a task. Copy
[`quota.example.yaml`](../quota.example.yaml) to your own `quota.yaml`, or set
`quota_file` in `corral.yaml` to a different path. Relative `quota_file` paths
are resolved beside `corral.yaml`. Relative paths inside the quota registry
are resolved beside that registry. Use aliases in snapshots and config, not
provider account IDs, organization IDs, or email addresses.

```sh
corral quota check
corral quota check --json
corral quota collect
corral quota collect --only pool-a --force
corral quota record pool-a acct-a:5h 41 --resets-at 2026-12-05T23:10:00Z
corral quota refusal pool-a --constraint acct-a:weekly --until 2026-12-11T08:00:00Z
corral quota snapshot --json
```

`check` validates the registry and checks only local readiness, such as whether
an executable, environment variable, or explicitly configured credential exists.
It does not run quota commands or make provider requests. A ready probe does not
prove the provider will accept the login. `check --json` prints one JSON entry
per local non-manual collector with its credential state, non-secret metadata
(such as Claude OAuth `expires_at`, `renewable`, and `account_hint`), any last
poll diagnostic read read-only from the local Store, and the CLI `login` command
when applicable. Use `collect --only NAME` to limit a
poll to one collector name, or use a collector type when it is not a configured
name. A collector's name defaults to its pool alias. Pools that explicitly share a
collector name and source are read together. Pass `--force` to `collect` to bypass finished
`POLL_STATE` cooldowns for the selected sources inside `claim_poll` while
preserving active in-flight reservation guards.

All quota commands honor `--config PATH`. Commands that use SQLite accept
`--state DIR` and use Corral's `controller.sqlite` in that directory. The default
is `$XDG_STATE_HOME/corral`, or `~/.local/state/corral` when unset. Specify
different state directories for independent overlays that reuse the same aliases.

## Optional quota aggregator

### Single host

On one host, `corral quota collect` and `corral quota snapshot --json` work
without an aggregator. To give a local dashboard HTTP access to the same local
Store, run `corral quota serve` with the same `--state` and `--config` as the
collector. It listens on `127.0.0.1:8787` by default. `--bind` and `--port`
override the corresponding `aggregator` settings. Local collection still
writes directly to the Store and does not need `--push`.

`GET /v1/quota/snapshot` returns the same JSON as the CLI. `GET /v1/quota/display`
returns schema-v2 display rows built from the same Store, using optional
`display.order` and `display.labels` settings in `quota.yaml` (defaulting to the
registry pool order and capitalized names). If you set
`read_token_env`, send that bearer token for snapshot, display, and advice requests.
`GET /v1/quota/advice` accepts `role`, `context`, `repo`, and `format` query
parameters. It defaults to JSON, or use `format=text` for the readable brief.
The route returns `advice_unavailable` (HTTP 501) until the advice module is
installed. For an unauthenticated `GET /v1/quota/healthz`, the server
returns counts and the oldest and newest reading ages, without pool or
collector names. With the read token it also returns the latest observation
time, age, and effective confidence for each collector and pool pair.

### Multi-host push

Run collectors on the hosts that hold provider logins. Set up an always-on
aggregator with the relevant pools and constraint IDs in its own registry.
The aggregator does not need any provider credentials.

1. On the aggregator, start from the commented block in
   [`quota.example.yaml`](../quota.example.yaml). Set `bind` to the private
   interface address, for example `100.100.100.10` on a tailnet. Configure
   a separate `read_token_env` and one `writers` entry per collector host,
   with only that host's pool aliases. Set the named variables in the
   server's process environment to distinct bearer tokens. The server
   reads them at startup, so restart it after rotation. It refuses to
   listen off loopback without a read token and at least one writer.
2. On each collector host, set `aggregator.url` to the aggregator origin,
   such as `http://100.100.100.10:8787`. Set `aggregator.push_token_env` and
   put only that host's writer token in the named environment variable.
   Collector hosts do not need the server's `writers` or `read_token_env`
   settings. Keep token values out of the registry and out of command lines.
   Use HTTPS or an encrypted private overlay. Plain HTTP pushes are
   accepted only for loopback or a literal tailnet IPv4 address in
   `100.64.0.0/10`. For HTTPS, terminate TLS outside `corral quota serve`.
3. Run `corral quota collect --push` every 5–15 minutes. For example, this
   crontab entry runs every 10 minutes. Supply the writer variable through
   the scheduler's private environment or a local credential wrapper.

   ```cron
   */10 * * * * /opt/example/bin/corral quota --config /opt/example/corral.yaml collect --push
   ```

Push writes to the local Store first and sends one batch, with a timeout and
without proxies or redirects. On failure it exits nonzero with a diagnostic
such as `push_unauthorized` or `push_rejected`. Local data is still available.
A later poll can resend a reused current cached observation. Push does not
backfill older history.

`POST /v1/quota/observations` accepts one observation or a batch of at most 64.
Exact replays count as duplicates. New observations must strictly increase
in `observed_at` within a pool. Batches report accepted and duplicate counts
and indexed rejection codes. Observations may include `reset_credits` as
described in [quota-routing.md](quota-routing.md#14-reset-aware-planning).
Manual reset plans are not pushed. Set them against the Store that serves advice.
`POST /v1/quota/refusals` accepts a `pool`,
`constraint`, and `until` and records the refusal in the same history as
`corral quota refusal`. Both endpoints require a writer's bearer token, only
accept JSON, and cap request bodies at 256 KiB.

## Collector settings

| Type | Source settings and selector names |
| --- | --- |
| `claude-oauth-usage` | Set exactly one of `config_dir` (reads its `.credentials.json`) or `keychain_service` (named macOS Keychain entry). Select `5h` and `weekly`, also known as `five_hour` and `seven_day`. Model-scoped weekly windows use selectors such as `weekly-fable` or `weekly_scoped:fable`. There is no environment fallback. Optional `poll_minutes` (5 to 240, default 5) sets the minimum time between reads; raise it for a login whose usage checks get rate limited. A change takes effect after the next read. Use the same value on every collector that reads the same login. |
| `codex-app-server` | Set `config_dir` for the login and optionally `binary` (default `codex`) and `sessions_dir` (default `sessions/` in that config directory). Use `bucket/primary`, `bucket/secondary`, or `bucket/5h` and `bucket/weekly` when the duration is available. `bucket` stands for the provider's local limit bucket key. |
| `antigravity-agy` | Set `home` to the directory the CLI uses for its login. Optionally set `binary` (default `agy`). Select by bucket ID or `group-slug/window`. Disabled buckets do not supply a reading. |
| `alibaba-token-plan` | Set `binary` to the official Bailian CLI and `home` to the directory the CLI uses for its login. The CLI handles its own OAuth session. Select by window such as `5h`, `weekly`, or `monthly`, or by response stem such as `per5Hour`. |
| `metered-balance` | Set `adapter` to `deepseek` or `moonshot`, and set one of `auth_env` (name of the balance API credential variable) or `keychain_service` (macOS Keychain service name; setting both is rejected). A balance is read at most once per hour per configured source, including failed attempts. |
| `command` | Set `argv` to a trusted local command and optionally name an `auth_env` or `keychain_service` (setting both is rejected; `keychain_service` passes the key to the child in `CORRAL_API_KEY`). The command owns its provider destination. It emits one schema-v1 object or an array with at most one object per pool. Its `pool`, `collector`, `kind` and constraint IDs must match the registry for the pools selected in this run. |
| `manual` | No source options. `record` writes one constraint observation, without copying or re-timestamping any earlier constraint. An operator may also record a manual reading on a pool with a collector. |

Hyphenated collector types match the design spec. Underscored spellings are also
accepted. Subprocesses receive only the small default environment plus settings
for that collector. In particular, Bailian receives only `PATH`, `HOME`, `LANG`
and `DO_NOT_TRACK=1`. No provider credentials are copied into SQLite.

Each pool declares its constraint IDs. Multiple pools may refer to the same ID.
By default, a single provider window can match by a constraint's suffix after
the last colon, such as `weekly`. For multiple model buckets or nonstandard
names, set the pool collector's `windows` mapping from provider selector to
local constraint ID. For example, `windows: {group-a/primary: 'acct-a:5h'}`
selects the first window of a fictional Codex bucket. Only mapped constraints
are stored when this mapping is present. No provider bucket IDs or labels are
copied into the Store. A pool with ambiguous matches reports `parse_error`
instead of combining buckets.

The optional top-level `constraints` mapping can provide a known
`window_minutes` per ID, for example `constraints: {'acct-a:custom': {window_minutes: 60}}`.
Unknown calendar durations are left null if not configured. Metered balances
report month-to-date spend only when present in the provider response.

## History and confidence

Observations and refusals are recorded separately. Snapshots show the latest
observation per configured pool that has one. A refusal records the constraint
and expiry of a classified provider refusal. A measurement of 100% or a generic
HTTP 429 is not a refusal.

Claude reuses its reading for five minutes, or for `poll_minutes` when set. A
value of 30 or more lets the reading age to `estimated` between reads. Failures
other than a rate limit are still retried after five minutes. An HTTP 401/403 backs off for one
hour and a 429 honors a bounded `Retry-After`. Codex falls back to its newest valid
local reading from the tails of `rollout-*.jsonl` files when the live request
fails. Cache hits and fallback readings preserve the actual observation time.
Only the live Codex response reports reset credits. The collector preserves
their available count and bounded expiry list, never credit metadata.
The ledger skips cached repetitions and fallbacks older than what it already
has. A new provider failure, if there is no usable fallback, is recorded as
`unknown` with a diagnostic code. Provider error text is never stored.

The `confidence` on an observation is its source label. A snapshot adds
`age_seconds` and `effective_confidence`, without changing the measured values.
The defaults are `cached` at 5 minutes, `estimated` at 30 minutes, `stale` at
120 minutes, and `unknown` at 48 hours. Override the four thresholds with the
`engine` settings shown in the example. M1 reads just those fields from that
block. It does not extrapolate a reading, compute blocking or weights, or
provide routing advice.
