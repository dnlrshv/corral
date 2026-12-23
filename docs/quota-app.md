# Corral menu-bar app — design spec (draft 4)

Status: phases 1 (corral pieces), 2 (app shell, `apps/macos/`) and 3 (logins) implemented; phase 4 (remote hosts) pending.
Requirement IDs (`APP-…`) are stable: tests and reviews cite them. IDs that
draft 1 had and draft 2 dropped are listed in §12 and are not reused.

## 1. Problem

Quota collection depends on several logins that expire or break without
anyone noticing:

- Claude Code renews its OAuth access token (about 8 h) only while that login
  is in use.
  - An account that sits idle loses its readings with `auth_expired`. That
    includes an account that has already hit its weekly limit.
  - The collector only reads the token. It cannot renew it.
  - After a rejected token, the collector holds off for an hour, so a fixed
    login can still look broken for up to an hour.
- The Codex and Antigravity CLIs keep their own logins. When those break, the
  collectors fall back to older readings and report no auth error at all.
- Some pools are collected on another host, which pushes its readings to the
  aggregator. Their logins can only be checked and fixed on that host.
- Metered API keys live in an environment file that launchd scripts source.

The owner finds out late, usually from a screen that says `auth_expired`. Then
they need a terminal session to fix it.

## 2. Goals and non-goals

Goals for v1:

1. Show the quota state at a glance in the macOS menu bar. Show the full
   per-pool view in a popover.
2. Show every credential that quota collection depends on, on this Mac and
   on configured remote hosts, with its state.
3. Fix credential problems from the app: sign in, renew, or enter an API key.
   No hand-typed terminal commands.
4. Keep Claude logins fresh, so that an idle account never drops its readings.
5. Reuse corral's existing collectors, aggregator and display logic. The app
   is a native shell around them. It is not a second implementation.

Non-goals for v1:

- Running the aggregator or the collectors. The existing LaunchAgents keep
  doing that; the app is a viewer and login manager on top of them.
- Routing, advice tuning and `corral quota run`. These stay in the CLI.
- Bundling Python. The app uses an installed `corral` (`uv tool install`).
- Distribution outside the owner's machines. Builds are local.
- Implementing any provider's OAuth flow or client ID. Sign-in and renewal
  always go through the provider's own CLI.
- Windows and Linux.

## 3. Architecture

```
                ┌────────────── Corral.app (Swift, MenuBarExtra) ──────────────┐
 menu bar / popover ← aggregator GET /v1/quota/display (read token)             │
 Logins panel ────── corral quota check --json   (local, credential-free output)│
              ────── provider CLIs in Terminal (claude auth login | codex login │
                     | agy login)                                               │
              ────── corral quota collect --only <collector> --force            │
 Keychain ────────── API keys (SecItemAdd) → collectors (keychain_service)      │
              ────── ssh <host> corral quota check --json | collect --force --push│
              ────── Terminal: ssh -t <host> <provider login>                  │
                └───────────────────────────────────────────────────────────────┘
 LaunchAgents (unchanged): corral quota serve, corral quota collect [--push]
```

- **corral (Python)** keeps all quota logic: collectors, Store, engine and
  aggregator. v1 adds:
  - a display route on the aggregator (§5);
  - `corral quota check --json`, a local credential report (§6);
  - `--force` on `collect` and keychain keys for metered and command
    collectors (§7).
- **The aggregator stays credential-free.** It never reads login files or
  keychains. Credential state is checked on the host that holds the
  credentials: the app runs `check --json` locally, and over SSH on each
  configured remote host (§6a).
- **Corral.app (Swift, macOS 14+)** has a menu bar item and popover, a Logins
  panel and Settings.
- **The quota display relay** (`examples/quota-display`) becomes a thin LAN
  proxy of the display route. The ESP32 screen and the app then show the same
  rows. Screen-only settings (rotation, brightness, following the relay host's
  screens) stay in the relay.

## 4. Requirements: menu bar and popover

- **APP-1.** The menu-bar title shows the most urgent pool as `<label>
  <used>%`, on a badge in its box's colour. Coloured text alone is hard to read
  over a wallpaper.
  - Most urgent is the first match: red before amber before green, then
    highest percent used, then earliest `exhausts_at`.
  - Pools that cannot take work now (`usable` is `false`, APP-14) are skipped:
    nothing can be done about them until they reset. Their boxes stay red.
  - Rows without a `pool` field (APP-13) are never chosen.
  - If every usable pool is green, the title shows a neutral icon only.
  - If no pool is usable, the title is `full` in red.
  - A metered pool shows its balance (`big`) instead of a percentage.
- **APP-2.** The popover shows one box per pool, in the order the display
  route returns, with the same fields and colours.
- **APP-3.** The app fetches the display route every 30 s, and once more each
  time the popover opens.
  - When the aggregator is unreachable, the boxes grey out and the footer says
    so with the time of the last success. This matches the display firmware.
- **APP-4.** A pool whose row carries a credential diagnostic
  (`auth_expired`, `no_credential`), or whose local credential state
  (APP-21) is not `ok`, shows a "Fix" action. It opens that credential in the
  Logins panel.
  - "Fix" appears only when a person has to act. A `renewable` credential that
    is `expiring` or `expired` renews itself (APP-23), so it shows no "Fix"
    unless renewing it failed (APP-23).
  - `unknown` alone shows no "Fix", because the failure may not be the login. It
    does when the row says `auth_expired` or `no_credential`.

## 5. Requirements: display route (corral)

- **APP-10.** `corral quota serve` adds `GET /v1/quota/display`.
  - It returns `{"v": 2, "as_of": <ISO 8601 UTC>, "rows": [...]}` using the
    row schema that `examples/quota-display/relay.py` produces (schema v2),
    extended by APP-13 (without screen-only settings such as `title`,
    `rotation`, or `brightness`).
  - It reads the same Store as `/v1/quota/snapshot` and uses the same read
    token.
  - Pool order and labels come from an optional `display:` block in
    `quota.yaml` (`order`, `labels`). Without it, the order is the pools'
    order in `quota.yaml` and labels are the defaults `relay.py` uses today.
- **APP-11.** The row logic moves from `relay.py` into the corral package.
  - Output for existing fields is unchanged. The tests in
    `tests/test_quota_display_relay.py` move with it.
  - `relay.py` proxies the route for LAN screens. Its `QUOTA_DISPLAY_POOLS`
    and `QUOTA_DISPLAY_LABELS` variables still override order and labels.
- **APP-13.** Each row gains three optional fields. Older firmware ignores
  unknown keys, so the schema version stays 2.
  - `pool`: the pool id;
  - `diagnostic`: the reading's diagnostic, untruncated (`auth_expired`,
    `no_credential`, `unavailable`, …), or absent;
  - `exhausts_at`: ISO 8601 time from the engine's `derived` block, or absent.

  The display's short `flag` text is unchanged.
- **APP-14.** Each row carries `usable`, a boolean. It is `false` when the pool
  cannot take work now: its window is blocked, it is 100% used, or its metered
  balance is empty. Otherwise it is `true`, also when there is no reading. When
  the field is absent (an older aggregator), the app treats a row as unusable
  if `pct` is 100 or more, or if it is a metered row in red (an empty balance).

## 6. Requirements: credentials

Each local collector depends on one credential. corral reports its state on
the host that holds it. The app shows the state and offers a fix.

- **APP-20.** `corral quota check --json` prints a JSON array with one entry
  per configured collector that runs on this host (`manual` is omitted), and
  exits `0` whenever valid JSON is produced.
  - Fields: `collector` (the name `--only` accepts), `pools`, `kind`, `state`,
    `renewable`, `expires_at`, `account_hint`, `last_error`, `login`.
  - `kind` is one of `claude-oauth`, `codex-login`, `agy-login`,
    `bailian-login`, `api-key`, `command`.
  - `login` is the sign-in command for that credential, as `{argv, env}`, or
    absent when there is none (APP-22). It holds only binary paths and
    environment variables whose values are folder paths.
  - `account_hint` is a non-identifying label such as the subscription type
    (`team`, `max`). It is never an email address or account id.
  - `last_error` is the diagnostic code of the source's last failed poll, if
    any.
  - The output never contains a token, key, refresh token or file contents.
  - The existing human-readable `check` output is unchanged.
- **APP-21.** States, per kind:

  | kind | how the state is found | states used |
  |---|---|---|
  | `claude-oauth` | the stored credential record: `expiresAt`, whether a refresh token exists, `subscriptionType` → `account_hint`; plus the last poll's diagnostic | `ok`, `expiring`, `expired`, `missing` |
  | `codex-login` | binary and folder exist; last live poll; optionally `codex login status` exit code (output discarded) | `ok`, `unknown`, `missing` |
  | `agy-login` | binary and folder exist; last live poll | `ok`, `unknown`, `missing` |
  | `bailian-login` (`alibaba-token-plan`) | binary exists; `bl auth status` exit code (output discarded); last live poll | `ok`, `expired`, `unknown`, `missing` |
  | `api-key` (`metered-balance`) | key present (environment or keychain); last poll's 401/403 | `ok`, `expired`, `missing` |
  | `command` | binary exists; last poll | `ok`, `unknown`, `missing` |

  - `ok`: usable, and not expiring within 2 h.
  - `expiring`: usable, but `expires_at` is within 2 h.
  - `expired`: past `expires_at`, or the provider rejected it on the last
    poll.
  - `missing`: no credential, binary or folder found.
  - `unknown`: the last poll failed for a reason that may or may not be the
    login (`unavailable`, `parse_error`, a reading that fell back to cached
    data).
  - `renewable` is `true` for `claude-oauth` when a refresh token exists. An
    expired, renewable credential is fixed by renewal (APP-23); an expired one
    without a refresh token needs sign-in (APP-22).
- **APP-21a.** The app shows `unmanaged` for pools that appear in the display
  route but in no `check` entry, local or remote, with the age of their last
  reading. It offers no fix for them, only the hint "collected on another
  machine" (with phase 4: "add the collecting host in Settings").
- **APP-22.** **Sign in.** For every entry with a `login` field the Logins
  panel always offers "Sign in", whatever the state. corral builds `login`
  from:
  - the provider's own command: `claude auth login`, `codex login`,
    `agy login` or `bl auth login`;
  - the environment from the pool's `launch.env` in `quota.yaml`
    (`CLAUDE_CONFIG_DIR`, `CODEX_HOME`, …), falling back to the collector's
    `config_dir` or `home`.

  The app opens Terminal and runs that command:
  - set inline (`env NAME=value … <cmd>`), because Terminal starts a login
    shell and not the app's environment;
  - built only from configured paths, each one shell-quoted, because
    AppleScript `do script` runs a shell string.

  For `claude-oauth` the command also unsets `CLAUDE_CODE_OAUTH_TOKEN`,
  `ANTHROPIC_API_KEY` and `ANTHROPIC_AUTH_TOKEN` (`env -u NAME …`), because
  Claude Code would use a token from the shell's environment in place of the
  stored login. If `login` sets no `CLAUDE_CONFIG_DIR`, an inherited one is unset
  too, because it would point Claude Code at another account.

  The app refuses a `login` that does not fit this: a program that is neither
  an absolute path nor a bare name, a variable whose value is not an absolute
  path, or a control character such as a line break anywhere. Terminal types
  the command, so a control character acts as a key press even inside quotes.

  If macOS does not let the app control Terminal, the panel says so and offers
  "Copy command".

  The app never captures Terminal output. Each time the user returns to the app
  it re-runs `check --json`, then APP-25, until the login is `ok` or 15 min have
  passed since "Sign in". A row that offers "Copy command" keeps offering it until
  a check says the login is `ok`.
- **APP-23.** **Keep fresh.** For each `claude-oauth` credential that is
  `renewable` and `expired`, and has been idle (its `expires_at` has not moved
  since the previous check), the app renews it through Claude Code itself, at
  most once per 30 min per login. Collectors with the same login environment
  share one login.
  - An `expiring` login is left alone. Claude Code renews its token only at the
    very end, so an earlier request would spend quota and change nothing. Logins
    are checked every 5 min, so the gap after the end is short.
  - The command is the cheapest one that refreshes the stored token (Q1),
    run with that pool's environment as in APP-22, and without the same
    variables, including an inherited `CLAUDE_CONFIG_DIR` if `login` sets none.
  - It runs in a new empty temporary folder, with stdout and stderr
    discarded, so no project context or hook output is read or kept.
  - It succeeded if `expires_at` moved, whatever the exit status (Q1).
  - It failed if the command ran to its end and the login is still `expired`,
    twice in a row. One attempt is not enough, because the network may not be
    back yet after the Mac wakes. A failure is remembered for APP-4 until the
    login recovers or the app quits.
  - A command that could not start or timed out says nothing about the login. The
    row says what happened, and it does not count as a failure.
  - "Renew now" does the same on demand, without waiting for the idle check or
    the 30 min. It is offered only when the login is `expired`.
  - The setting "Keep Claude logins fresh" (on by default) turns the automatic
    renewal off, for users whose logins something else renews.
  - The app logs only the exit status and the new `expires_at`.
- **APP-24.** **API keys.** For local `api-key` credentials the Logins panel
  offers "Set key".
  - The app writes the key with `SecItemAdd` into the login keychain under
    service `corral:<collector>`. The key never appears on a command line, in
    a file, a log or the clipboard.
  - A badly formed key and a failed keychain write have different messages.
  - The item's access list trusts `/usr/bin/security`, so corral run from a
    LaunchAgent can read it without a confirmation prompt.
  - The user then sets `keychain_service: corral:<collector>` on that
    collector (APP-30); the panel shows the exact line to add.
- **APP-25.** After any fix (APP-22 to APP-24), the app runs
  `corral quota collect --only <collector> --force` (APP-31) and re-reads
  `check --json` and the display route. The new state is visible within 30 s
  of the collect finishing.
  - The row shows progress, and a plain message if a step fails. The message
    stays until a later check succeeds.
  - Each step uses a check that started after the step before it ended.
  - The app checks first and does not collect while the credential is `missing`.
    A new API key is `missing` until its `keychain_service` line is in
    `quota.yaml`. Collecting then would record `no_credential` over the good
    readings of a service that has the key in its own environment.

## 6a. Requirements: remote hosts

A remote host is a machine that collects some pools and pushes them to the
aggregator (`collect --push`). The app manages its credentials over SSH.

- **APP-26.** Settings holds a list of remote hosts. Each has:
  - an SSH destination, normally an alias from `~/.ssh/config`;
  - the corral command on that host, as a path (default `corral`). A host
    that runs corral from a source checkout points this at a small wrapper
    script that sets `--config` and `--state`.
- **APP-27.** **Check.** Every 5 min, and when the Logins panel opens, the
  app runs `ssh -o BatchMode=yes -o ConnectTimeout=10 <host> <corral> quota
  check --json` for each host.
  - Entries are shown grouped under the host's name.
  - If SSH fails, the host's last known entries are shown as `unknown` with
    "host unreachable" and the time of the last successful check.
- **APP-28.** **Sign in.** "Sign in" on a remote entry opens Terminal with
  `ssh -t <host> env NAME=value … <argv>`, built from the entry's `login`
  field.
  - Providers whose login opens a browser open it on the remote host. Where
    the CLI offers a URL or device-code flow, the user can finish in a
    browser on this Mac. The app does nothing special for either.
- **APP-29.** **After a remote fix**, the app runs `ssh <host> <corral> quota
  collect --only <collector> --force --push`, then re-checks that host and
  re-reads the display route.
- **APP-29a.** Renewal (APP-23) and "Set key" (APP-24) are local only in v1.
  For a remote `claude-oauth` credential that is `expired`, the app offers
  "Sign in".

## 7. Requirements: collectors (corral)

- **APP-30.** `metered-balance` and `command` collectors
  accept `keychain_service` as an alternative to `auth_env`.
  - corral reads the key with `security find-generic-password -s <service>
    -w`, and passes it to `command` children only via the child environment
    (`CORRAL_API_KEY` when `keychain_service` is used, never on argv or disk).
  - Setting both is a configuration error.
  - The source's cache key tags `keychain_service` (`keychain:<service>`) separately
    from `auth_env`.
- **APP-31.** `corral quota collect --only <collector> --force` bypasses finished
  `POLL_STATE` cooldowns for the selected sources inside `claim_poll`, then
  polls as usual.
  - This bypasses the failure hold-off whatever its length (5 min, 1 h after
    401/403, 1 h for metered, or a `Retry-After`).
  - The existing concurrency guard (`claim_poll`) still applies, so active
    in-flight claims are never cleared or bypassed.
  - Without `--force`, behaviour is unchanged.
- **APP-32.** The `claude-oauth-usage` collector exposes, through `check
  --json` only, `expires_at`, `renewable` and `account_hint` from the
  credential record it already reads.
- **APP-33.** The `claude-oauth-usage` collector accepts `poll_minutes`, a
  number from 5 to 240 (default 5): the minimum time between two usage reads.
  - It applies after a successful read and after a 429. A longer
    `Retry-After` still wins.
  - Other failures keep their existing hold-off.
  - Changing it keeps the cached reading and takes effect after the next
    read. `--force` still bypasses it.
  - Collectors that read the same login must use the same value; otherwise
    the shorter one decides how often the login is read.

## 8. Requirements: app settings

- **APP-40.** Settings holds:
  - the aggregator URL;
  - the path to `corral` and to `quota.yaml` (defaults: `corral` on `PATH`
    of a login shell, and corral's default config path);
  - "Keep Claude logins fresh" (APP-23);
  - launch at login, through `SMAppService`.
- **APP-41.** The app never starts, stops or edits the aggregator or
  collector LaunchAgents.

## 9. Security and privacy

- **APP-50.** The aggregator read token lives in the keychain
  (`corral:aggregator-read`).
  - The app sends it only to the configured aggregator URL, and only if that
    URL is HTTPS, or HTTP to loopback or a tailnet address (the same rule as
    `endpoint.aggregator_url`).
  - Redirects are refused, so the token cannot follow one.
- **APP-51.** Provider credentials stay where their CLI keeps them. The app
  stores only metered API keys and the aggregator token, and only in the
  keychain.
- **APP-52.** No credential, email address or account id appears in the
  menu, popover, logs or crash reports. Only `account_hint` does.
  - Child process output shown in the app is redacted first.
  - URLs are never logged with their query string.
- **APP-53.** The public repository holds no host names, addresses, tokens or
  account aliases from any deployment. The app reads them from local
  settings.
- **APP-54.** Keychain items the app creates keep working across rebuilds.
  Ad-hoc signing gives each build a new identity, so access is granted to
  `/usr/bin/security` (APP-24), not to the app's own identity.
  - Checked on macOS 15 with a throwaway keychain: `security` reads, without a
    prompt, an item that an ad-hoc signed program added this way.
  - The manual test in `apps/macos/README.md` covers a LaunchAgent.
- **APP-55.** Remote commands are built only from the host settings and the
  `login` fields that host's own `check --json` returned.
  - SSH joins its arguments into one remote shell string, so every argument
    is shell-quoted before it is passed.
  - Non-interactive calls use `BatchMode=yes`, so they never prompt.
  - `check --json` output is parsed as JSON and never shown raw.

## 10. Open questions

- **Q1 (answered 2026-12-13).** `claude auth status` only reads the stored
  token; it does not renew an expired one. `claude -p ok` on the cheapest model,
  run as in APP-23, renews it, even when the account is at its weekly limit (the
  command then exits non-zero, which APP-23 treats as success if `expires_at`
  moved). APP-23 uses that command.

## 11. Delivery

Each phase is its own PR, with tests derived from the requirements above.

1. **corral pieces:** APP-10, APP-11, APP-13, APP-20, APP-21, APP-30 to
   APP-32. Python, pytest.
2. **App shell:** a Swift package under `apps/macos/`, covering APP-1 to
   APP-4, APP-14, APP-21a, APP-40, APP-41 and APP-50 to APP-53. The Logins
   panel is read-only until phase 3.
   - Swift Testing covers urgency ordering, row decoding, state mapping, the token
     origin rule and redaction.
3. **Logins:** APP-22 to APP-25 and APP-54. Each provider gets a manual test
   script for the interactive parts.
4. **Remote hosts:** APP-26 to APP-29a and APP-55, tested against one real
   remote host.

## 12. Changes from draft 1

Draft 4 (owner, 2026-12-23, after a mockup): the title skips pools that cannot
take work (APP-1, APP-14), and "Fix" appears only when a person has to act
(APP-4).

Draft 2 follows a second-opinion review against the code.

- The credential route on the aggregator (old APP-20) became a local
  `corral quota check --json`, so the aggregator stays credential-free.
- Codex and Antigravity get honest states (`ok`/`unknown`/`missing`), because
  their collectors never report auth errors. "Sign in" is always offered.
- `--force` clears the poll reservation; the hold-off can be an hour, not
  5 minutes. `--only` takes a collector name.
- Rows gain `pool`, `diagnostic` and `exhausts_at` (APP-13).
- Dropped: the supervisor (old APP-40 to APP-42, phase 4) and moving screen
  settings into `quota.yaml` (old APP-12). Old APP-43 became part of APP-40.
- Security: keys written with `SecItemAdd`, isolated renewal, quoted
  Terminal commands, token origin rule, no redirects.
- Old Q2 and Q3 were decided by the owner: viewer only, most urgent pool in
  the title.

Draft 3 (owner, 2026-12-13): remote hosts are managed over SSH (§6a), which
answers old Q4. `check --json` now returns the sign-in command (`login`), and
the Bailian CLI login (`bl`) is its own kind.
