# Corral for the macOS menu bar

Shows urgent quota in the menu bar and the aggregator's display rows in a popover.
The app shows local collector login states and lets you fix them. `corral
quota serve` and your scheduled `corral quota collect` keep doing the work. Remote hosts
are a later phase of the [design spec](../../docs/quota-app.md).

## Build and install

Needs macOS 14 or later and Swift 6 (Xcode or the Command Line Tools).

```sh
apps/macos/build-app.sh            # or: --arch arm64|x86_64, --version X.Y.Z
cp -R apps/macos/dist/Corral.app /Applications/
open /Applications/Corral.app
```

The signature is ad hoc, so the app is meant for the Mac that built it. A copy that was
downloaded or sent is blocked by Gatekeeper until you allow it.

## Settings

| Setting | Meaning |
| --- | --- |
| URL | The aggregator's origin, such as `http://100.64.0.5:8787`. HTTPS, or HTTP to a loopback or tailnet IP address. |
| Read token | The value behind `aggregator.read_token_env`. Stored in the login keychain as `corral:aggregator-read`. |
| Path to corral | Empty: `corral` on your login shell's `PATH`. |
| Path to quota.yaml | Empty: Corral's default. `corral.yaml` beside it works too; other file names do not. |
| Keep Claude logins fresh | On: renews an idle Claude login after it has expired. Turn it off if something else renews your logins. |
| Show only the icon in the menu bar | Off: the most urgent pool is shown next to the icon, such as "Codex 91%". On: just the icon. |
| Open at login | Registers the app as a login item. |

## Logins

- **Sign in** opens Terminal with the provider's own login command. macOS asks once
  whether Corral may control Terminal. If you refuse, the row offers the command to copy.
  When you return to Corral, it checks the login and reads its quota again. A row has no
  "Sign in" if its folder in `quota.yaml` is not an absolute path. Sign-in commands are
  written for zsh and bash.
- **Renew now** appears once a Claude login has expired; Claude Code does not renew it
  earlier. It runs `claude -p ok --model haiku` with that login, in an empty
  temporary folder. This is one very small request on that account. With "Keep Claude
  logins fresh" on, Corral does the same by itself, at most every 30 minutes per login. The
  menu shows "Fix" after two renewals in a row have failed.
- **Set key** stores an API key in the login keychain as `corral:<collector>` and shows the
  `keychain_service` line to put in `quota.yaml` in place of `auth_env`.

### Manual test

These steps change real logins, so no automated test covers them. Install a build, set it
up in Settings and open Logins.

| Provider | Steps | Expected |
| --- | --- | --- |
| Any, first time | Click Sign in and refuse when macOS asks about Terminal. | The row says so. "Copy command" puts the command on the clipboard. Allow Corral again in System Settings › Privacy & Security › Automation. |
| Claude | In the shell profile, export `ANTHROPIC_API_KEY=x`. Click Sign in, finish in the browser, return to Corral. | Terminal shows `env -u … claude auth login`. The row shows "Checking…", "Reading quota…", then OK with a new end time. |
| Claude, renewal | Leave a login unused until its row says Expired, with keep fresh off. Click Renew now. | "Renewing…", then OK with a later end time, also at the weekly limit. No `corral-renewal-` folder stays in `$TMPDIR`. |
| Claude, keep fresh | The same with keep fresh on, and wait for two checks (10 minutes). | The login renews without a click. `log show --last 1h --info --predicate 'subsystem == "io.github.dnlrshv.corral"'` shows only an exit status and a time. |
| Codex | Click Sign in, finish, return. | Terminal shows `env CODEX_HOME=… codex login`. The row returns to OK. |
| Antigravity | The same. | Terminal shows `env HOME=… agy login`. Both pools it feeds get new readings. |
| Bailian | The same. | Terminal shows `env HOME=… bl auth login`. The row returns to OK. |
| API key | Click Set key and store the key. Put the line in `quota.yaml`, click Done. | "Waiting for the keychain_service line" until the line is there, then "Key accepted". |
| API key from a LaunchAgent | After that, run `launchctl kickstart gui/$(id -u)/<your collect agent>`. | A new reading, and no keychain prompt. Repeat after rebuilding the app. |

## Development

In `apps/macos`, run `swift build` and `swift test`. `CorralQuotaKit` holds the logic and
its tests; `CorralApp` holds the views. To look at a view without running the app:

```sh
swift run CorralApp --render popover --display Fixtures/display.json \
  --check Fixtures/check.json --appearance dark --out popover.png
```

`--render` also takes `logins`, `fixes` (the logins during a fix) and `titles`. It reads
only those files, and uses no network, keychain or other program. The fixtures are invented.
