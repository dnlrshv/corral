# Local quota collection (M1)

Quota collection is opt-in and does not change which provider runs a task. Copy
[`quota.example.yaml`](../quota.example.yaml) to your own `quota.yaml`, or set
`quota_file` in `corral.yaml` to a different path. Relative `quota_file` paths
are resolved beside `corral.yaml`. Relative paths inside the quota registry
are resolved beside that registry. Use aliases in snapshots and config, not
provider account IDs, organization IDs, or email addresses.

```sh
corral quota check
corral quota collect
corral quota collect --only pool-a
corral quota record pool-a acct-a:5h 41 --resets-at 2026-12-05T23:10:00Z
corral quota refusal pool-a --constraint acct-a:weekly --until 2026-12-11T08:00:00Z
corral quota snapshot --json
```

`check` validates the registry and checks only local readiness, such as whether
an executable, environment variable, or explicitly configured credential exists.
It does not run quota commands or make provider requests. A ready probe does not
prove the provider will accept the login. Use `collect --only NAME` to limit a
poll to one collector name, or use a collector type when it is not a configured
name. A collector's name defaults to its pool alias. Pools that explicitly share a
collector name and source are read together.

All quota commands honor `--config PATH`. Commands that use SQLite accept
`--state DIR` and use Corral's `controller.sqlite` in that directory. The default
is `$XDG_STATE_HOME/corral`, or `~/.local/state/corral` when unset. Specify
different state directories for independent overlays that reuse the same aliases.
`collect --push` is not available in M1.

## Collector settings

| Type | Source settings and selector names |
| --- | --- |
| `claude-oauth-usage` | Set exactly one of `config_dir` (reads its `.credentials.json`) or `keychain_service` (named macOS Keychain entry). Select `5h` and `weekly`, also known as `five_hour` and `seven_day`. There is no environment fallback. |
| `codex-app-server` | Set `config_dir` for the login and optionally `binary` (default `codex`) and `sessions_dir` (default `sessions/` in that config directory). Use `bucket/primary`, `bucket/secondary`, or `bucket/5h` and `bucket/weekly` when the duration is available. `bucket` stands for the provider's local limit bucket key. |
| `antigravity-agy` | Set `home` to the directory the CLI uses for its login. Optionally set `binary` (default `agy`). Select by bucket ID or `group-slug/window`. Disabled buckets do not supply a reading. |
| `alibaba-token-plan` | Set `binary` to the official Bailian CLI and `home` to the directory the CLI uses for its login. The CLI handles its own OAuth session. Select by window such as `5h`, `weekly`, or `monthly`, or by response stem such as `per5Hour`. |
| `metered-balance` | Set `adapter` to `deepseek` or `moonshot`, and set `auth_env` to the name of the balance API credential variable. A balance is read at most once per hour per configured source, including failed attempts. |
| `command` | Set `argv` to a trusted local command and optionally name an `auth_env`. The command owns its provider destination. It emits one schema-v1 object or an array with at most one object per pool. Its `pool`, `collector`, `kind` and constraint IDs must match the registry for the pools selected in this run. |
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

Claude reuses its reading for five minutes. An HTTP 401/403 backs off for one
hour and a 429 honors a bounded `Retry-After`. Codex falls back to its newest valid
local reading from the tails of `rollout-*.jsonl` files when the live request
fails. Cache hits and fallback readings preserve the actual observation time.
The ledger skips cached repetitions and fallbacks older than what it already
has. A new provider failure, if there is no usable fallback, is recorded as
`unknown` with a diagnostic code. Provider error text is never stored.

The `confidence` on an observation is its source label. A snapshot adds
`age_seconds` and `effective_confidence`, without changing the measured values.
The M1 defaults are `cached` at 5 minutes, `estimated` at 30 minutes, `stale` at
120 minutes, and `unknown` at 48 hours. Override the four thresholds with the
`engine` settings shown in the example. M1 reads just those fields from that
block. It does not extrapolate a reading, compute blocking or weights, or
provide routing advice.
